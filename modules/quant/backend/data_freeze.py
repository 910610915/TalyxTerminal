"""Capture a research universe, raw bars and every selected auxiliary under one immutable id."""
from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
import pandas as pd
from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from ..native import capabilities as CAP
from . import market_inputs as M
from . import research_calendar, research_inputs
from .freeze_extras import freeze_auxiliaries
from .freeze_store import DataFreezeStore, apply_adjustment_factors, digest, encoded
from .research_data import column_names, labels_of

DERIVATIVE_EXTRAS = frozenset({
    "open_interest",
    "long_short_account_ratio",
    "top_trader_account_ratio",
    "top_trader_position_ratio",
    "taker_volume",
    "liquidations",
    "derived_value",
})
EXTRA_KINDS = frozenset({
    "industry", "shares", "corporate_actions", "financials", "st", "margin", "limits",
    "funding", "mark", "index", "premium", "fx",
    *DERIVATIVE_EXTRAS,
})
SUB_MINUTE_TIMEFRAMES = CAP.SUB_MINUTE_TIMEFRAMES
OPTIONAL_BAR_FIELDS = ("buyVolume", "sellVolume", "delta", "spread")


def normalize_symbol_list(raw: Any) -> list[str]:
    """Extract deduplicated string symbol/instrument IDs from strings or ``{"instrument": {...}}`` dicts."""
    if not raw or not isinstance(raw, (list, tuple, set)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        sym: str | None = None
        if isinstance(item, str):
            text = item.strip()
            if text:
                sym = text
        elif isinstance(item, dict):
            inst = item.get("instrument") if isinstance(item.get("instrument"), dict) else item
            for key in ("instrumentId", "symbol", "displaySymbol", "ticker"):
                val = inst.get(key)
                if isinstance(val, str) and val.strip():
                    sym = val.strip()
                    break
        if not sym:
            raise ContractError("invalid_input", t("Provide a valid Market symbol or instrument ID."), {"input": item})
        if sym not in seen:
            seen.add(sym)
            out.append(sym)
    return out


def normalize_index_spec(raw: Any) -> dict[str, Any] | None:
    """Normalize an index selection dict (either ``{"symbol", "at"}`` or ``{"instrument": {...}, "asOf"}``)."""
    if not raw or not isinstance(raw, dict):
        return None
    sym = raw.get("symbol")
    if not sym and isinstance(raw.get("instrument"), dict):
        inst = raw["instrument"]
        sym = inst.get("instrumentId") or inst.get("symbol") or inst.get("displaySymbol")
    if not isinstance(sym, str) or not sym.strip():
        return None
    out: dict[str, Any] = {"symbol": sym.strip()}
    at = raw.get("at") if raw.get("at") is not None else raw.get("asOf")
    if at is not None and at != "":
        out["at"] = at
    return out


def universe_request(data):
    """Code selection uses one explicit, auditable candidate universe."""
    by_code = data.get("universe") == "code"
    scope = data.get("candidates") if by_code else data
    if by_code and (not isinstance(scope, dict) or not any(scope.get(k) for k in ("symbols", "list", "index"))):
        raise ContractError("invalid_input", t("Choose symbols, a list or an index as the code's candidates."))
    return {"symbols": scope.get("symbols"), "list_id": scope.get("list") or scope.get("listId"),
            "index": scope.get("index"), "by_code": by_code}


def _frame(raw, inst, timeframe, clock):
    times = raw["time"] // M.MS
    dates = labels_of(times, "1d", clock["timezone"], clock["dayStart"])
    days = pd.to_datetime(dates, unit="ms").dt.date.astype(str)
    closes = raw["closeTime"].astype("int64") // M.MS
    opened = times
    if timeframe == "1d":
        opened, closes = research_calendar.daily_times(days, clock, inst["instrumentId"])
    if (closes <= opened).any():
        raise ContractError("conflict", t("Market returned invalid bar times."))
    known = research_calendar.availability_ms(raw, closes)
    cols: dict[str, Any] = {
        "time": times, "openAt": opened, "closeAt": closes, "knownAt": known, "sessionDate": days,
        "label": dates if timeframe.endswith("d") else times, "instrumentId": inst["instrumentId"],
        "column": inst["column"], **{key: raw[key].astype("float64") for key in M.FIELDS},
        "turnover": raw["turnover"].astype("float64") if "turnover" in raw else np.nan,
        "mp": 1.0, "mv": 1.0,
    }
    for opt in OPTIONAL_BAR_FIELDS:
        if opt in raw:
            cols[opt] = raw[opt].astype("float64")
    frame = pd.DataFrame(cols)
    from .materials import check_history
    check_history(frame, {"instrument": inst})
    return frame


def _apply_factors(frame, factors):
    """Only a known, effective action changes the price and split coordinates of adjacent decisions."""
    apply_adjustment_factors(frame, factors)


def _membership(frame, intervals):
    from .freeze_store import compute_membership_mask

    return compute_membership_mask(frame, intervals)


def _report_stage(call: Any, stage: str, *, done: int | None = None, total: int | None = None) -> None:
    if call is None:
        return
    payload: dict[str, Any] = {"stage": stage}
    if done is not None and total is not None and total > 0:
        payload.update(done=done, total=total, progress=done / total)
    call.progress(payload)


class FreezeService:
    def __init__(self, ctx, store: DataFreezeStore, lists):
        self.ctx = ctx
        self.store = store
        self.lists = lists

    async def _universe(self, symbols, list_id, index, window, *, cache_only: bool = False):
        names = normalize_symbol_list(symbols)
        selection = normalize_index_spec(index)
        if sum(bool(value) for value in (names, list_id, selection)) != 1:
            raise ContractError("invalid_input", t("Specify exactly one of symbols, list or index."))
        members = None
        if list_id:
            names = normalize_symbol_list(self.lists.read(list_id)["members"])
        if selection:
            members = await research_inputs.read_pages(
                self.ctx, {**window, "data": "members", "index": selection}, cache_only=cache_only,
            )
            names = list(dict.fromkeys(r["instrumentId"] for r in members["rows"] if r["instrumentId"]))
        if not names:
            raise ContractError("no_data", t("The requested universe has no identifiable members."))
        matches = await M.lookup(self.ctx, "symbols", names, include_codes=True)
        instruments = {}
        for name, match in zip(names, matches, strict=True):
            record = M.require_match(match)["instrument"]
            decision = CAP.workbench_admission(record, "freeze")
            if not decision.allowed:
                raise ContractError("unsupported", decision.reason or t("Unsupported research instrument {symbol}.", symbol=record.get("symbol", name)))
            iid = record["instrumentId"]
            if name.startswith(("vi1_", "vi2_")) and name != iid and match.get("previousId") != name:
                raise ContractError("conflict", t("Market returned the wrong instrument for {name}.", name=name))
            if iid not in instruments:
                identity = {**record, "codes": match["codes"]}
                instruments[iid] = {**identity, "identityRevision": digest(encoded(identity)), "inputs": [],
                                    "currency": record.get("currency") or record.get("quote")}
            instruments[iid]["inputs"].append(name)
        records = list(instruments.values())
        for record, column in zip(records, column_names(records), strict=True):
            record["column"] = column
        return records, members

    async def allocation_auxiliaries(self, start, end, allocation, *, call=None, cache_only: bool = False):
        """Pure strategy pools need a market clock even without comparison series."""
        clocks = {cal: await research_calendar.trading_sessions(self.ctx, cal, start, end)
                  for cal in allocation["strategyCalendars"]}
        info = {"coverage": {"start": start, "end": end}, "instruments": [], "revisions": {}, "calendars": clocks}
        request = {"start": start, "end": end}
        extras = await freeze_auxiliaries(
            self.ctx, [], info, request, "1d",
            strategy=None, allocation=allocation, call=call, cache_only=cache_only,
        )
        committed = await asyncio.to_thread(self.store.write_freeze, fingerprint_payload=request, timeframe="1d",
                                            start_date=start, end_date=end, bars=pd.DataFrame(), info=info, extras=extras)
        return committed["freezeId"]

    async def _materialize_stock_factors(
        self,
        used: list[dict[str, Any]],
        clocks: dict[str, Any],
        start: str,
        end: str | None,
        window: dict[str, Any],
        *,
        timeframe: str,
        revisions: dict[str, Any],
        source: str | None = None,
        materialize_daily: bool = True,
        call: Any = None,
        cache_only: bool = False,
    ) -> dict[str, list[dict[str, Any]]]:
        """Materialize daily prices (if intraday) and fetch corporate-action adjustment factors for stocks."""
        stocks_inst = [inst for inst in used if inst.get("adjustmentEligible")]
        factors: dict[str, list[dict[str, Any]]] = defaultdict(list)
        if not stocks_inst:
            return factors
        _report_stage(call, "fetching_factors")
        read_fill = "none" if cache_only else "await"
        if materialize_daily and timeframe != "1d":
            for inst in stocks_inst:
                iid = inst["instrumentId"]
                bounds = research_calendar.window_ns(clocks[inst["calendarId"]], start, end)
                _, daily = await M.read_window(
                    self.ctx, M.price_series(inst, "1d", False), *bounds, fill=read_fill, source=source,
                )
                revisions.setdefault(iid, {})["daily"] = daily
        stock_ids = [inst["instrumentId"] for inst in stocks_inst]
        result = await research_inputs.read_pages(
            self.ctx, {**window, "symbols": stock_ids, "data": "factors"}, cache_only=cache_only,
        )
        for row in result["rows"]:
            factors[row["instrumentId"]].append(row)
        for meta in result["coverage"]:
            revisions.setdefault(meta["instrumentId"], {})["factors"] = meta
        return factors

    async def _read_standard_bars(
        self,
        instruments: list[dict[str, Any]],
        clocks: dict[str, Any],
        first_day: str,
        last_day: str | None,
        start: str,
        end: str | None,
        window: dict[str, Any],
        timeframe: str,
        *,
        index: Any,
        members: Any,
        intervals: dict[str, list[dict[str, Any]]],
        signal: dict[str, Any] | None,
        strategy: dict[str, Any] | None,
        revisions: dict[str, Any],
        dropped: list[dict[str, Any]],
        used: list[dict[str, Any]],
        frames: dict[str, pd.DataFrame],
        source: str | None,
        call: Any,
        cache_only: bool,
    ) -> tuple[str, str, dict[str, list[dict[str, Any]]]]:
        read_fill = "none" if cache_only else "await"
        for pos, inst in enumerate(instruments):
            _report_stage(call, "fetching_bars", done=pos, total=len(instruments))
            iid, cal = inst["instrumentId"], inst["calendarId"]
            if cal not in clocks:
                sig_filters = signal.get("filters") if isinstance(signal, dict) else None
                listing_days = int(sig_filters.get("newListingDays") or 0) if isinstance(sig_filters, dict) else 0
                clocks[cal] = await research_calendar.trading_sessions(
                    self.ctx, cal, first_day, last_day, listing_days=listing_days, intraday=timeframe != "1d",
                    include_next=signal is not None or strategy is not None,
                )
            clock = clocks[cal]
            inst.update(timezone=clock["timezone"], dayStart=clock["dayStart"])
            bounds = research_calendar.window_ns(clock, start, end)
            series = M.price_series(inst, timeframe, False)
            raw, rev = await M.read_window(self.ctx, series, *bounds, fill=read_fill, source=source)
            revisions[iid] = {"bars": rev, "identity": inst["identityRevision"]}
            if raw.empty:
                dropped.append({"instrumentId": iid, "symbol": inst["column"], "reason": "no_data"})
                continue
            frame = await asyncio.to_thread(_frame, raw, inst, timeframe, clock)
            if members and not normalize_index_spec(index).get("at"):
                frame["isMember"] = _membership(frame, intervals[iid])
            rev.update(first=int(frame["time"].iat[0]), last=int(frame["time"].iat[-1]),
                       firstKnownAt=int(frame["knownAt"].min()), lastKnownAt=int(frame["knownAt"].max()))
            inst["source"] = (rev["source"] or {}).get("sourceId")
            frames[iid] = frame
            used.append(inst)
            if inst["adjustmentEligible"] and timeframe != "1d":
                _, daily = await M.read_window(self.ctx, M.price_series(inst, "1d", False), *bounds, fill=read_fill, source=source)
                revisions[iid]["daily"] = daily

        if not frames:
            msg = (
                t("No cached bars were available locally for the selected symbols and date range.")
                if cache_only
                else t("No bars were available from Market for the selected symbols and date range.")
            )
            raise ContractError("no_data", msg, {"dropped": dropped, **({"cacheOnly": True} if cache_only else {})})
        # Market derives cash-dividend factors from daily prices. These must be materialized first.
        factors = await self._materialize_stock_factors(
            used, clocks, start, end, window,
            timeframe=timeframe, revisions=revisions, source=source, materialize_daily=False,
            call=call, cache_only=cache_only,
        )
        for iid, rows in factors.items():
            _apply_factors(frames[iid], rows)
        first = min(frame["sessionDate"].iat[0] for frame in frames.values())
        last = max(frame["sessionDate"].iat[-1] for frame in frames.values())
        return first, last, factors

    async def _commit_and_hand_over_bars(
        self,
        *,
        request: dict[str, Any],
        timeframe: str,
        first: str,
        last: str,
        bars: pd.DataFrame,
        info: dict[str, Any],
        extra_data: dict[str, Any],
        stream_parts: dict[str, list[dict[str, Any]]],
        requested_extras: list[str],
        coverage: dict[str, Any],
        export: bool,
    ) -> dict[str, Any]:
        if stream_parts:
            committed = await asyncio.to_thread(
                self.store.write_freeze_v3,
                fingerprint_payload=request,
                timeframe=timeframe,
                start_date=first,
                end_date=last,
                bars=bars,
                info=info,
                extras=extra_data,
                streams=dict(stream_parts),
                time_unit="ns",
                export=export,
            )
        else:
            committed = await asyncio.to_thread(
                self.store.write_freeze,
                fingerprint_payload=request,
                timeframe=timeframe,
                start_date=first,
                end_date=last,
                bars=bars,
                info=info,
                extras=extra_data,
                export=export,
            )
        fid = committed["freezeId"]
        result: dict[str, Any] = {"freezeId": fid, "coverage": coverage}
        if not export:
            return result
        with self.store.lease(fid):
            refs = {}
            for kind, part in (committed["info"].get("extras") or {}).items():
                if isinstance(part, dict) and part.get("file"):
                    name = part["file"]
                    refs[kind] = await self.ctx.hand_over(self.store.freeze_dir(fid) / name, name, move=False)
            path = await asyncio.to_thread(self.store.bars_path, fid)
            if path.is_file():
                result["bars"] = await self.ctx.hand_over(path, "bars.parquet", move=False)
            result.update(info=await self.ctx.hand_over(committed["infoPath"], "info.json", move=False),
                          extras=refs or None)
        return result

    async def freeze_bars(
        self, *, symbols=None, list_id=None, index=None, timeframe="1d", start: str,
        end=None, extras=None, call=None, strategy=None, allocation=None, export=True, by_code=False, signal=None,
        derived_series=None, magnifier_timeframe=None, tick_kind=None, fill_ticks=True,
        source: str | None = None, replace_source: bool = False, cache_only: bool = False,
        filing_date_mode: str = "strict", raw_financials: list[dict[str, Any]] | None = None,
    ) -> dict:
        from ..native.fundamentals import FILING_DATE_MODES, validate_raw_financials

        if filing_date_mode not in FILING_DATE_MODES:
            raise ContractError("invalid_input", t("Unsupported filingDateMode: {mode}", mode=filing_date_mode))
        norm_raw_fin = validate_raw_financials(raw_financials)
        requested_extras = sorted(set(extras or []))
        if "liquidations" in requested_extras and tick_kind in ("quotes", "trades"):
            raise ContractError(
                "unsupported",
                t(
                    "Liquidations extra is only supported in bar mode (without intrabar tick simulation) in this release; "
                    "switch to bar mode or remove 'liquidations' from extras."
                ),
                details={"code": "liquidations_unsupported_in_tick_mode", "eventMode": tick_kind},
            )
        unknown = set(requested_extras) - EXTRA_KINDS
        if unknown:
            raise ContractError("invalid_input", t("Unsupported freeze extras: {items}", items=", ".join(sorted(unknown))))
        if norm_raw_fin and "financials" not in requested_extras:
            requested_extras.append("financials")
            requested_extras.sort()
        if derived_series and "derived_value" not in requested_extras:
            requested_extras.append("derived_value")
        window = {"start": start, **({"end": end} if end else {}), "asOf": datetime.now(UTC).isoformat()}
        instruments, members = await self._universe(symbols, list_id, index, window, cache_only=cache_only)
        clocks, frames, revisions, dropped, used = {}, {}, {}, [], []
        first_day, last_day = start, end
        if allocation and allocation.get("strategyCalendars"):
            first_day = min(start, allocation["strategyStart"])
            if end:
                last_day = max(end, allocation["strategyEnd"])
            for cal in allocation["strategyCalendars"]:
                clocks[cal] = await research_calendar.trading_sessions(self.ctx, cal, first_day, last_day)
        intervals = defaultdict(list)
        if members:
            for row in members["rows"]:
                intervals[row["instrumentId"]].append(row)

        use_stream_bars = timeframe in SUB_MINUTE_TIMEFRAMES
        stream_parts: dict[str, list[dict[str, Any]]] = defaultdict(list)
        if use_stream_bars:
            _report_stage(call, "fetching_bars")
            first, last = await self._capture_stream_bars(
                instruments, clocks, first_day, last_day, start, end, timeframe,
                include_next=signal is not None or strategy is not None,
                revisions=revisions, dropped=dropped, used=used, stream_parts=stream_parts,
                source=source, replace_source=replace_source, cache_only=cache_only,
            )
            factors = await self._materialize_stock_factors(
                used, clocks, start, end, window,
                timeframe=timeframe, revisions=revisions, source=source, materialize_daily=True,
                call=call, cache_only=cache_only,
            )
        else:
            first, last, factors = await self._read_standard_bars(
                instruments, clocks, first_day, last_day, start, end, window, timeframe,
                index=index, members=members, intervals=intervals, signal=signal, strategy=strategy,
                revisions=revisions, dropped=dropped, used=used, frames=frames,
                source=source, call=call, cache_only=cache_only,
            )

        if magnifier_timeframe:
            _report_stage(call, "fetching_magnifier")
            await self._capture_stream(
                used, clocks, start, end,
                capability="ohlcv", stream_kind="magnifier", timeframe=magnifier_timeframe,
                stream_parts=stream_parts, fill="none" if cache_only else "missing",
                source=source, replace_source=replace_source,
            )
            await self._capture_magnifier_perp_basis_streams(
                used, clocks, start, end,
                magnifier_timeframe=magnifier_timeframe,
                strategy=strategy,
                stream_parts=stream_parts,
                cache_only=cache_only,
                source=source,
                replace_source=replace_source,
            )
        if tick_kind in ("quotes", "trades"):
            _report_stage(call, "fetching_ticks")
            await self._capture_stream(
                used, clocks, start, end,
                capability=tick_kind, stream_kind=tick_kind, timeframe=None,
                stream_parts=stream_parts, fill="none" if (cache_only or not fill_ticks) else "missing",
                source=source, replace_source=replace_source,
            )

        active = {inst["calendarId"] for inst in used}
        if timeframe == "1d":
            daily_annual = annual = 365 if active & {"24_7", "CRYPTO"} else 252
        else:
            daily_annual, annual = research_calendar.annual_counts([clocks[k] for k in active], timeframe, last)
        coverage = {"requested": len(instruments), "used": len(used), "droppedTotal": len(dropped),
                    "droppedSample": dropped[:20], "start": first, "end": last}
        info = {
            "annualization": annual, "dailyAnnualization": daily_annual,
            "barAnnualization": annual, "instruments": used, "coverage": coverage, "dropped": dropped,
            "revisions": revisions, "calendars": clocks, "members": members, "factors": dict(factors),
        }
        if signal:
            if "fx" not in requested_extras:
                from .allocation_prep import money

                if len({money(inst.get("currency") or inst.get("quote")) for inst in used} - {""}) > 1:
                    requested_extras.append("fx")
            caps = [CAP.classify_instrument(inst) for inst in used]
            markets_used = {cap.market for cap in caps}
            sig_filters = signal.get("filters") if isinstance(signal.get("filters"), dict) else {}
            if (
                bool(signal.get("includeFunding", True))
                and any(cap.market == "CRYPTO_PERP" or cap.market_type == "swap" for cap in caps)
                and "funding" not in requested_extras
            ):
                requested_extras.append("funding")
            need_limits = (
                (bool(signal.get("includeStampDuty", True)) and bool(markets_used & {"CN", "HK", "TW"}))
                or (bool(signal.get("enforcePriceLimits", True)) and bool(markets_used & {"CN", "TW"}))
            )
            if need_limits and "limits" not in requested_extras:
                requested_extras.append("limits")
            if bool(sig_filters.get("excludeSt", True)) and "CN" in markets_used and "st" not in requested_extras:
                requested_extras.append("st")
        if allocation and bool(allocation.get("includeFunding", True)) and "funding" not in requested_extras:
            if any(inst.get("marketType") == "swap" for inst in used):
                requested_extras.append("funding")
        extra_data = await freeze_auxiliaries(self.ctx, requested_extras, info, window, timeframe,
                                             strategy=strategy, allocation=allocation,
                                             derived_series=derived_series, source=source,
                                             filing_date_mode=filing_date_mode,
                                             raw_financials=norm_raw_fin,
                                             call=call, cache_only=cache_only)
        if strategy is not None:
            from .intelligence import snapshot
            archive = await snapshot(self.ctx, used)
            if archive is not None:
                extra_data["intelligence"] = archive
        # A retired contract's nanosecond retirement timestamp is part of its wire
        # identity. Convert only after every series ID has been validated by Market.
        for inst in used:
            for key in ("listedFrom", "delistedAt", "retiredAt", "expiry"):
                if inst.get(key) is not None:
                    inst[key] = M.ms(inst[key])
        bars = await asyncio.to_thread(pd.concat, list(frames.values()), ignore_index=True) if frames else pd.DataFrame()
        request = {"start": start, "end": end, "symbols": normalize_symbol_list(symbols),
                   "index": normalize_index_spec(index), "list": list_id, "byCode": by_code}
        if "financials" in requested_extras or filing_date_mode != "strict" or norm_raw_fin:
            request["filingDateMode"] = filing_date_mode
            if norm_raw_fin:
                request["rawFinancials"] = norm_raw_fin
        return await self._commit_and_hand_over_bars(
            request=request, timeframe=timeframe, first=first, last=last, bars=bars, info=info,
            extra_data=extra_data, stream_parts=stream_parts, requested_extras=requested_extras,
            coverage=coverage, export=export,
        )

    async def _capture_stream_bars(
        self,
        instruments: list[dict[str, Any]],
        clocks: dict[str, Any],
        first_day: str,
        last_day: str | None,
        start: str,
        end: str | None,
        timeframe: str,
        *,
        include_next: bool,
        revisions: dict[str, Any],
        dropped: list[dict[str, Any]],
        used: list[dict[str, Any]],
        stream_parts: dict[str, list[dict[str, Any]]],
        source: str | None = None,
        replace_source: bool = False,
        cache_only: bool = False,
    ) -> tuple[str, str]:
        from . import market_capture

        selections = []
        inst_windows = {}
        for inst in instruments:
            iid, cal = inst["instrumentId"], inst["calendarId"]
            if cal not in clocks:
                clocks[cal] = await research_calendar.trading_sessions(
                    self.ctx, cal, first_day, last_day, intraday=True, include_next=include_next,
                )
            clock = clocks[cal]
            inst.update(timezone=clock["timezone"], dayStart=clock["dayStart"])
            lower_ns, upper_ns = research_calendar.window_ns(clock, start, end)
            since_ms = lower_ns // M.MS
            until_ms = (upper_ns // M.MS) if upper_ns is not None else int(datetime.now(UTC).timestamp() * 1000)
            inst_windows[iid] = (since_ms, until_ms)
            selections.append({"instrument": inst, "series": M.price_series(inst, timeframe, False)})
        captured = await market_capture.capture(
            self.ctx,
            {
                "selections": selections,
                "windows": inst_windows,
                "since": min(w[0] for w in inst_windows.values()),
                "until": max(w[1] for w in inst_windows.values()),
                "fill": "none" if cache_only else "missing",
                "allowEmpty": True,
                **({"source": source, "replaceSource": replace_source} if source else {}),
            },
            owner="freeze",
            freeze_store=self.store,
        )
        for sel in captured["manifest"]["selections"]:
            inst = sel["instrument"]
            iid = inst["instrumentId"]
            revisions[iid] = {"bars": {"revision": sel["version"], "source": sel["source"]}, "identity": inst["identityRevision"]}
            if not sel["files"]:
                dropped.append({"instrumentId": iid, "symbol": inst["column"], "reason": "no_data"})
                continue
            inst["source"] = (sel["source"] or {}).get("sourceId")
            used.append(inst)
            for fref in sel["files"]:
                stream_parts["bars"].append({
                    "srcPath": fref["path"],
                    "sha256": fref.get("sha256"),
                    "instrumentId": iid,
                    "kind": "bars",
                    "timeframe": fref.get("timeframe") or timeframe,
                    "label": fref.get("content"),
                    "rows": int(fref.get("rows") or 0),
                    "startNs": int(fref.get("startNs") or 0),
                    "endNs": int(fref.get("endNs") or 0),
                    "timeUnit": fref.get("timeUnit") or "ns",
                })
        if not used:
            msg = (
                t("No cached bars were available locally for the selected symbols and date range.")
                if cache_only
                else t("No bars were available from Market for the selected symbols and date range.")
            )
            raise ContractError(
                "no_data",
                msg,
                {"dropped": dropped, **({"cacheOnly": True} if cache_only else {})},
            )
        return start[:10], (end or datetime.now(UTC).date().isoformat())[:10]

    async def _capture_magnifier_perp_basis_streams(
        self,
        used: list[dict[str, Any]],
        clocks: dict[str, Any],
        start: str,
        end: str | None,
        *,
        magnifier_timeframe: str,
        strategy: dict[str, Any] | None,
        stream_parts: dict[str, list[dict[str, Any]]],
        cache_only: bool = False,
        source: str | None = None,
        replace_source: bool = False,
    ) -> None:
        """Capture real sub-timeframe mark/index Parquet streams for perpetuals in magnifier mode."""
        perp_used = [inst for inst in used if str(inst.get("marketType") or "").lower() == "swap"]
        if not perp_used or strategy is None:
            return
        from . import strategy_settings
        from .run_data_plan import resolve_mark_index_timeframe

        _, eff_strat = strategy_settings.resolve(used, strategy)
        ex = eff_strat.get("exchange") or {}
        stop_trigger = str(ex.get("stopTrigger") or "last")
        liq_enabled = bool(ex.get("liquidation", True))
        needed_bases: list[str] = []
        if stop_trigger == "mark" or liq_enabled:
            needed_bases.append("mark")
        if stop_trigger == "index":
            needed_bases.append("index")
        if not needed_bases:
            return

        ref_tf = resolve_mark_index_timeframe(magnifier_timeframe)
        for basis in needed_bases:
            if ref_tf != magnifier_timeframe:
                raise ContractError(
                    "unavailable",
                    t(
                        "Magnifier mode at '{timeframe}' requires real sub-timeframe {basis} bars for perpetual contracts, "
                        "which Market does not publish at this granularity. Switch stopTrigger to 'last' or use intrabar='tick'.",
                        timeframe=magnifier_timeframe,
                        basis=basis,
                    ),
                    details={"code": "magnifier_basis_unavailable", "basis": basis, "timeframe": magnifier_timeframe},
                )
            stream_kind = f"magnifier_{basis}"
            try:
                await self._capture_stream(
                    perp_used, clocks, start, end,
                    capability="ohlcv", stream_kind=stream_kind, timeframe=magnifier_timeframe,
                    stream_parts=stream_parts, fill="none" if cache_only else "missing",
                    source=source, replace_source=replace_source, price_basis=basis,
                )
            except ContractError as exc:
                if exc.code in ("unsupported", "no_data", "not_found", "unavailable"):
                    raise ContractError(
                        "unavailable",
                        t(
                            "Magnifier mode requires real sub-timeframe {basis} bars for perpetual contracts, "
                            "which are unavailable from Market. Switch stopTrigger to 'last' or use intrabar='tick'.",
                            basis=basis,
                        ),
                        details={"code": "magnifier_basis_unavailable", "basis": basis, "timeframe": magnifier_timeframe},
                    ) from exc
                raise
            covered_iids = {
                str(p.get("instrumentId") or "")
                for p in stream_parts.get(stream_kind) or ()
                if int(p.get("rows") or 0) > 0
            }
            missing = [
                str(inst.get("displaySymbol") or inst.get("symbol") or inst["instrumentId"])
                for inst in perp_used
                if str(inst["instrumentId"]) not in covered_iids
            ]
            if missing:
                raise ContractError(
                    "unavailable",
                    t(
                        "Magnifier mode requires real sub-timeframe {basis} bars for perpetual contracts ({symbols}), "
                        "which are unavailable from Market. Switch stopTrigger to 'last' or use intrabar='tick'.",
                        basis=basis,
                        symbols=", ".join(missing[:5]),
                    ),
                    details={
                        "code": "magnifier_basis_unavailable",
                        "basis": basis,
                        "timeframe": magnifier_timeframe,
                        "symbols": missing,
                    },
                )

    async def _capture_stream(
        self,
        instruments: list[dict[str, Any]],
        clocks: dict[str, Any],
        start: str,
        end: str | None,
        *,
        capability: str,
        stream_kind: str,
        timeframe: str | None,
        stream_parts: dict[str, list[dict[str, Any]]],
        fill: str = "missing",
        source: str | None = None,
        replace_source: bool = False,
        price_basis: str | None = None,
    ) -> None:
        from vocabulary.instruments import MarketInstrument, market_data_series

        from . import market_capture

        selections = []
        inst_windows = {}
        for inst in instruments:
            iid = inst["instrumentId"]
            clock = clocks[inst["calendarId"]]
            lower_ns, upper_ns = research_calendar.window_ns(clock, start, end)
            since_ms = lower_ns // M.MS
            until_ms = (upper_ns // M.MS) if upper_ns is not None else int(datetime.now(UTC).timestamp() * 1000)
            inst_windows[iid] = (since_ms, until_ms)
            if capability == "ohlcv":
                series = (
                    M.price_series(inst, timeframe, False, price_basis=price_basis)
                    if price_basis
                    else M.price_series(inst, timeframe, False)
                )
            else:
                series = market_data_series(
                    MarketInstrument.from_wire(inst),
                    capability,  # type: ignore[arg-type]
                    timeframe=timeframe,
                ).to_dict()
            selections.append({"instrument": inst, "series": series})
        captured = await market_capture.capture(
            self.ctx,
            {
                "selections": selections,
                "windows": inst_windows,
                "since": min(w[0] for w in inst_windows.values()),
                "until": max(w[1] for w in inst_windows.values()),
                "fill": fill,
                "allowEmpty": True,
                **({"source": source, "replaceSource": replace_source} if source else {}),
            },
            owner=f"freeze:{stream_kind}",
            freeze_store=self.store,
        )
        for sel in captured["manifest"]["selections"]:
            iid = sel["instrument"]["instrumentId"]
            for fref in sel["files"]:
                stream_parts[stream_kind].append({
                    "srcPath": fref["path"],
                    "sha256": fref.get("sha256"),
                    "instrumentId": iid,
                    "kind": stream_kind,
                    "timeframe": fref.get("timeframe") or timeframe,
                    "label": fref.get("content"),
                    "rows": int(fref.get("rows") or 0),
                    "startNs": int(fref.get("startNs") or 0),
                    "endNs": int(fref.get("endNs") or 0),
                    "timeUnit": fref.get("timeUnit") or "ns",
                })

    async def _build_tick_freeze_info(
        self,
        *,
        instruments: list[dict[str, Any]],
        used: list[dict[str, Any]],
        dropped: list[dict[str, Any]],
        clocks: dict[str, Any],
        members: Any,
        stream_parts: dict[str, list[dict[str, Any]]],
        requested_extras: list[str],
        tick_kind: str,
        start: str,
        end: str | None,
        window: dict[str, Any],
        strategy: dict[str, Any] | None,
        derived_series: list[dict[str, Any]] | None,
        source: str | None,
        call: Any,
        cache_only: bool,
        filing_date_mode: str = "strict",
        raw_financials: list[dict[str, Any]] | None = None,
    ) -> tuple[str, str, dict[str, Any], dict[str, Any], dict[str, Any]]:
        revisions = {inst["instrumentId"]: {"identity": inst["identityRevision"]} for inst in used}
        factors: dict[str, list[dict[str, Any]]] = {}
        if "corporate_actions" in requested_extras:
            factors = dict(
                await self._materialize_stock_factors(
                    used, clocks, start, end, window,
                    timeframe="1m", revisions=revisions, source=source, materialize_daily=True,
                    call=call, cache_only=cache_only,
                )
            )
        first = start[:10]
        last = (end or datetime.now(UTC).date().isoformat())[:10]
        active = {inst["calendarId"] for inst in used}
        annual = 365 if active & {"24_7", "CRYPTO"} else 252
        coverage = {
            "requested": len(instruments),
            "used": len(used),
            "droppedTotal": len(dropped),
            "droppedSample": dropped[:20],
            "start": first,
            "end": last,
            "eventMode": tick_kind,
            "rows": sum(int(p.get("rows") or 0) for p in stream_parts.get(tick_kind) or []),
        }
        info: dict[str, Any] = {
            "annualization": annual,
            "dailyAnnualization": annual,
            "barAnnualization": annual,
            "eventMode": tick_kind,
            "instruments": used,
            "coverage": coverage,
            "dropped": dropped,
            "revisions": revisions,
            "calendars": clocks,
            "members": members,
            "factors": factors,
        }
        extra_data = await freeze_auxiliaries(
            self.ctx, requested_extras, info, window, "1m",
            strategy=strategy, allocation=None, derived_series=derived_series, source=source,
            filing_date_mode=filing_date_mode, raw_financials=raw_financials,
            call=call, cache_only=cache_only,
        )
        for inst in used:
            for key in ("listedFrom", "delistedAt", "retiredAt", "expiry"):
                if inst.get(key) is not None:
                    inst[key] = M.ms(inst[key])
        return first, last, coverage, info, extra_data

    async def freeze_ticks(
        self,
        *,
        symbols=None,
        list_id=None,
        index=None,
        tick_kind: str = "quotes",
        start: str,
        end: str | None = None,
        extras: list[str] | None = None,
        strategy: dict[str, Any] | None = None,
        fill: str = "missing",
        by_code: bool = False,
        derived_series: list[dict[str, Any]] | None = None,
        source: str | None = None,
        replace_source: bool = False,
        call: Any = None,
        cache_only: bool = False,
        filing_date_mode: str = "strict",
        raw_financials: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Freeze real quotes or trades directly into a schemaVersion=3 multi-stream freeze (zero-copy hardlinks)."""
        from ..native.fundamentals import FILING_DATE_MODES, validate_raw_financials

        if tick_kind not in ("quotes", "trades"):
            raise ContractError("invalid_input", t("tick_kind must be quotes or trades."))
        if filing_date_mode not in FILING_DATE_MODES:
            raise ContractError("invalid_input", t("Unsupported filingDateMode: {mode}", mode=filing_date_mode))
        norm_raw_fin = validate_raw_financials(raw_financials)
        requested_extras = sorted(set(extras or []))
        if "liquidations" in requested_extras:
            raise ContractError(
                "unsupported",
                t(
                    "Liquidations extra is only supported in bar mode (without intrabar tick simulation) in this release; "
                    "switch to bar mode or remove 'liquidations' from extras."
                ),
                details={"code": "liquidations_unsupported_in_tick_mode", "eventMode": tick_kind},
            )
        if norm_raw_fin and "financials" not in requested_extras:
            requested_extras.append("financials")
            requested_extras.sort()
        if derived_series and "derived_value" not in requested_extras:
            requested_extras.append("derived_value")
        window = {"start": start, **({"end": end} if end else {}), "asOf": datetime.now(UTC).isoformat()}
        instruments, members = await self._universe(symbols, list_id, index, window, cache_only=cache_only)
        clocks: dict[str, Any] = {}
        for inst in instruments:
            cal = inst["calendarId"]
            if cal not in clocks:
                clocks[cal] = await research_calendar.trading_sessions(
                    self.ctx, cal, start, end, intraday=True, include_next=strategy is not None,
                )
            inst.update(timezone=clocks[cal]["timezone"], dayStart=clocks[cal]["dayStart"])

        stream_parts: dict[str, list[dict[str, Any]]] = defaultdict(list)
        _report_stage(call, "fetching_ticks")
        await self._capture_stream(
            instruments, clocks, start, end,
            capability=tick_kind, stream_kind=tick_kind, timeframe=None,
            stream_parts=stream_parts, fill="none" if cache_only else fill,
            source=source, replace_source=replace_source,
        )
        covered_iids = {part["instrumentId"] for part in stream_parts.get(tick_kind) or []}
        used = [inst for inst in instruments if inst["instrumentId"] in covered_iids]
        dropped = [
            {"instrumentId": inst["instrumentId"], "symbol": inst["column"], "reason": "no_data"}
            for inst in instruments
            if inst["instrumentId"] not in covered_iids
        ]
        if not used:
            msg = (
                t("No cached real {kind} data was available locally for the selected symbols and date range.", kind=tick_kind)
                if cache_only
                else t("No real {kind} data was available from Market for the selected symbols and date range.", kind=tick_kind)
            )
            raise ContractError(
                "no_data",
                msg,
                {"dropped": dropped, **({"cacheOnly": True} if cache_only else {})},
            )
        first, last, coverage, info, extra_data = await self._build_tick_freeze_info(
            instruments=instruments, used=used, dropped=dropped, clocks=clocks, members=members,
            stream_parts=stream_parts, requested_extras=requested_extras, tick_kind=tick_kind,
            start=start, end=end, window=window, strategy=strategy, derived_series=derived_series,
            source=source, call=call, cache_only=cache_only,
            filing_date_mode=filing_date_mode, raw_financials=norm_raw_fin,
        )
        request = {
            "start": start, "end": end, "symbols": normalize_symbol_list(symbols),
            "index": normalize_index_spec(index), "list": list_id, "byCode": by_code,
            "eventMode": tick_kind,
        }
        if "financials" in requested_extras or filing_date_mode != "strict" or norm_raw_fin:
            request["filingDateMode"] = filing_date_mode
            if norm_raw_fin:
                request["rawFinancials"] = norm_raw_fin
        committed = await asyncio.to_thread(
            self.store.write_freeze_v3,
            fingerprint_payload=request,
            timeframe=tick_kind,
            start_date=first,
            end_date=last,
            bars=None,
            info=info,
            extras=extra_data,
            streams=dict(stream_parts),
            time_unit="ns",
            export=False,
        )
        return {"freezeId": committed["freezeId"], "coverage": coverage, "info": committed["info"]}


def _coverage_ts_to_ns(value: Any) -> int | None:
    """Parse a Market coverage timestamp (ISO-8601 string or epoch ns int/numeric string) into UTC int64 ns."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, np.integer)):
        iv = int(value)
        return iv * 1_000_000 if 0 < abs(iv) < 10**14 else iv
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.lstrip("-").isdigit():
            iv = int(text)
            return iv * 1_000_000 if 0 < abs(iv) < 10**14 else iv
        ts = pd.Timestamp(text)
        ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")
        return int(ts.as_unit("ns").value)
    return None


def _unpack_coverage_rows(resp: dict[str, Any]) -> list[dict[str, Any]]:
    """Decode Market's ``table_page`` coverage response (``columns`` + positional ``rows``) into row dicts."""
    raw_rows = resp.get("rows")
    if isinstance(raw_rows, list):
        cols_meta = resp.get("columns") or []
        col_names = [
            str(c.get("name") or "") if isinstance(c, dict) else str(c)
            for c in cols_meta
        ]
        out: list[dict[str, Any]] = []
        for row in raw_rows:
            if isinstance(row, dict):
                out.append(row)
            elif isinstance(row, (list, tuple)) and col_names:
                out.append({name: row[idx] if idx < len(row) else None for idx, name in enumerate(col_names)})
        return out
    return [item for item in (resp.get("items") or resp.get("series") or ()) if isinstance(item, dict)]


def _extract_coverage_bounds(row: dict[str, Any]) -> tuple[int | None, int | None]:
    """Read local stored coverage ``(start_ns, end_ns)`` from a ``market.read_coverage`` row."""
    local = row.get("local")
    rng = (local.get("range") if isinstance(local, dict) else None) or row.get("range") or row.get("coveredRange")
    if isinstance(rng, dict):
        return _coverage_ts_to_ns(rng.get("start")), _coverage_ts_to_ns(rng.get("end"))
    return _coverage_ts_to_ns(row.get("start")), _coverage_ts_to_ns(row.get("end"))


async def _fetch_tick_coverage_map(
    ctx: Any,
    symbols_req: list[str],
    tick_kind: str,
) -> dict[str, tuple[int | None, int | None]]:
    from .materials import plain

    by_iid: dict[str, tuple[int | None, int | None]] = {}
    batch_size = M.COVERAGE_BATCH_SIZE
    for start in range(0, len(symbols_req), batch_size):
        batch = symbols_req[start:start + batch_size]
        cursor: str | None = None
        page_limit = min(10_000, max(100, len(batch) * 4))
        while True:
            req: dict[str, Any] = {"symbols": batch, "data": tick_kind, "limit": page_limit}
            if cursor is not None:
                req["cursor"] = cursor
            cov_resp = plain(await ctx.call("market.read_coverage", req))
            for row in _unpack_coverage_rows(cov_resp):
                row_kind = row.get("data") or row.get("capability")
                iid = row.get("instrumentId")
                if not iid or (row_kind is not None and row_kind != tick_kind):
                    continue
                lo, hi = _extract_coverage_bounds(row)
                prev = by_iid.get(iid)
                if prev is None or (lo is not None and hi is not None and (prev[0] is None or prev[1] is None)):
                    by_iid[iid] = (lo, hi)
                elif lo is not None and hi is not None and prev[0] is not None and prev[1] is not None:
                    by_iid[iid] = (min(prev[0], lo), max(prev[1], hi))
            cursor = cov_resp.get("nextCursor")
            if not cursor:
                break
    return by_iid


def _now_utc_ns() -> int:
    return int(datetime.now(UTC).timestamp() * 1_000_000_000)


def _is_bare_iso_date(value: str | None) -> bool:
    if not isinstance(value, str):
        return False
    text = value.strip()
    return len(text) == 10 and text[4:5] == "-" and text[7:8] == "-"


def _parse_coverage_request_bounds(
    start: str,
    end: str | None,
    *,
    now_limit_ns: int,
) -> tuple[int, int, str | None]:
    """Parse requested ``(start, end)`` strings into UTC int64 ns without truncating bare ``end`` dates to 00:00Z."""
    start_str = str(start).strip()
    start_ts = pd.Timestamp(start_str)
    start_ns = int((start_ts.tz_localize("UTC") if start_ts.tzinfo is None else start_ts.tz_convert("UTC")).as_unit("ns").value)
    end_clean = str(end).strip() if end is not None else ""
    if end_clean and end_clean.lower() != "latest":
        if _is_bare_iso_date(end_clean):
            end_ts = pd.Timestamp(f"{end_clean}T23:59:59Z")
        else:
            end_ts = pd.Timestamp(end_clean)
            end_ts = end_ts.tz_localize("UTC") if end_ts.tzinfo is None else end_ts.tz_convert("UTC")
        return start_ns, int(end_ts.as_unit("ns").value), end_clean
    return start_ns, now_limit_ns, None


async def _fetch_coverage_clocks(
    ctx: Any,
    instruments: list[dict[str, Any]],
    start: str,
    end_arg: str | None,
) -> dict[str, dict[str, Any]]:
    """Fetch verified trading calendars for instruments that declare ``calendarId`` (when ctx supports it)."""
    if ctx is None or not hasattr(ctx, "call"):
        return {}
    mock_actions = getattr(ctx, "actions", None)
    if isinstance(mock_actions, dict) and "market.calendar.sessions" not in mock_actions:
        return {}
    cal_ids = list(dict.fromkeys(
        str(inst["calendarId"])
        for inst in instruments
        if isinstance(inst, dict) and inst.get("calendarId")
    ))
    if not cal_ids:
        return {}
    clocks: dict[str, dict[str, Any]] = {}
    for cal_id in cal_ids:
        try:
            clocks[cal_id] = await research_calendar.trading_sessions(ctx, cal_id, start, end_arg)
        except ContractError as exc:
            if exc.code in ("unavailable", "not_found", "unknown_action"):
                continue
            raise
    return clocks


def _calendar_aligned_bounds(
    clock: dict[str, Any] | None,
    start: str,
    end_arg: str | None,
    *,
    default_start_ns: int,
    default_end_ns: int,
    now_limit_ns: int,
) -> tuple[int, int]:
    """Resolve effective trading-session bounds ``(eff_start_ns, eff_end_ns)`` skipping weekends/holidays."""
    if not isinstance(clock, dict) or not clock.get("timezone"):
        return default_start_ns, default_end_ns
    try:
        cal_start_ns, cal_end_ns = research_calendar.window_ns(clock, start, end_arg)
    except ContractError:
        return default_start_ns, default_end_ns
    upper_cap_ns = cal_end_ns if cal_end_ns is not None else now_limit_ns
    if end_arg is None:
        upper_cap_ns = min(upper_cap_ns, now_limit_ns)
    sessions = clock.get("sessions") or {}
    overlapping: list[tuple[int, int]] = []
    if isinstance(sessions, dict):
        for bounds in sessions.values():
            if not isinstance(bounds, (list, tuple)) or len(bounds) < 2:
                continue
            s_open_ns = int(bounds[0]) * 1_000_000
            s_close_ns = int(bounds[1]) * 1_000_000
            if s_close_ns > cal_start_ns and s_open_ns < upper_cap_ns:
                overlapping.append((s_open_ns, s_close_ns))
    if overlapping:
        eff_start_ns = max(cal_start_ns, min(item[0] for item in overlapping))
        eff_end_ns = min(upper_cap_ns, max(item[1] for item in overlapping))
        if eff_start_ns <= eff_end_ns:
            return eff_start_ns, eff_end_ns
    # Subtract 1s from exclusive next-day trading-day start when falling back without session bounds.
    fallback_end = (upper_cap_ns - 1_000_000_000) if (cal_end_ns is not None and _is_bare_iso_date(end_arg)) else upper_cap_ns
    return cal_start_ns, max(cal_start_ns, fallback_end)


def _evaluate_tick_gaps(
    instruments: list[dict[str, Any]],
    by_iid: dict[str, tuple[int | None, int | None]],
    start_ns: int,
    end_ns: int | None,
    *,
    per_iid_bounds: dict[str, tuple[int, int | None]] | None = None,
) -> tuple[list[dict[str, Any]], int | None]:
    gaps: list[dict[str, Any]] = []
    earliest_ns: int | None = None
    max_eff_end_ns: int | None = end_ns
    all_have_usable_tail = True
    has_late_start = False
    for inst in instruments:
        iid = inst["instrumentId"]
        sym = inst.get("displaySymbol") or inst.get("symbol") or iid
        inst_start_ns, inst_end_ns = (per_iid_bounds or {}).get(iid, (start_ns, end_ns))
        if inst_end_ns is not None:
            max_eff_end_ns = inst_end_ns if max_eff_end_ns is None else min(max_eff_end_ns, inst_end_ns)
        cov_start, cov_end = by_iid.get(iid, (None, None))
        if cov_start is None or cov_end is None or cov_end <= inst_start_ns:
            gaps.append({"instrumentId": iid, "symbol": sym, "reason": "missing_local_ticks", "coveredStart": None, "coveredEnd": None})
            all_have_usable_tail = False
            continue
        cov_start_iso = pd.Timestamp(cov_start, unit="ns", tz="UTC").date().isoformat()
        cov_end_iso = pd.Timestamp(cov_end, unit="ns", tz="UTC").date().isoformat()
        is_late = cov_start > inst_start_ns
        is_early_end = inst_end_ns is not None and cov_end < inst_end_ns
        if is_late:
            has_late_start = True
            gaps.append({"instrumentId": iid, "symbol": sym, "reason": "late_tick_start", "coveredStart": cov_start_iso, "coveredEnd": cov_end_iso})
            earliest_ns = cov_start if earliest_ns is None else max(earliest_ns, cov_start)
        if is_early_end:
            all_have_usable_tail = False
            gaps.append({"instrumentId": iid, "symbol": sym, "reason": "early_tick_end", "coveredStart": cov_start_iso, "coveredEnd": cov_end_iso})
    if not has_late_start or not all_have_usable_tail or earliest_ns is None:
        earliest_ns = None
    elif max_eff_end_ns is not None and earliest_ns >= max_eff_end_ns:
        earliest_ns = None
    return gaps, earliest_ns


def _is_crypto_instrument(inst: dict[str, Any]) -> bool:
    if not isinstance(inst, dict):
        return False
    if str(inst.get("calendarId") or "").upper() in ("24_7", "CRYPTO"):
        return True
    asset_class = str(inst.get("assetClass") or "").lower()
    market_type = str(inst.get("marketType") or "").lower()
    if asset_class == "crypto":
        return market_type in ("spot", "swap", "")
    return market_type == "swap" and not asset_class


def _crypto_archive_tail_suggestion(
    instruments: list[dict[str, Any]],
    tick_kind: str,
    start: str,
    end: str | None,
    now_limit_ns: int,
    *,
    gaps: list[dict[str, Any]] | None = None,
    by_iid: dict[str, tuple[int | None, int | None]] | None = None,
    per_iid_bounds: dict[str, tuple[int, int | None]] | None = None,
    default_end_ns: int | None = None,
) -> tuple[str | None, str | None]:
    """Suggest truncating crypto trades requests to the latest published daily archive when recent 1-2 days lack archives."""
    crypto_iids = {
        str(inst.get("instrumentId") or "")
        for inst in instruments
        if _is_crypto_instrument(inst) and inst.get("instrumentId")
    }
    if tick_kind != "trades" or not crypto_iids:
        return None, None
    utc_today = datetime.fromtimestamp(now_limit_ns / 1_000_000_000, tz=UTC).date()
    cutoff_date = utc_today - timedelta(days=2)
    archived_cutoff = cutoff_date.isoformat()
    end_clean = str(end).strip() if end is not None else ""
    req_end_day = utc_today.isoformat() if (not end_clean or end_clean.lower() == "latest") else end_clean[:10]
    if req_end_day <= archived_cutoff or archived_cutoff < str(start).strip()[:10]:
        return None, None
    if gaps is not None:
        cutoff_end_ns = int(
            datetime(cutoff_date.year, cutoff_date.month, cutoff_date.day, 23, 59, 59, tzinfo=UTC).timestamp()
            * 1_000_000_000
        )
        has_crypto_unarchived_tail_gap = False
        for gap in gaps:
            iid = str(gap.get("instrumentId") or "")
            if iid not in crypto_iids or gap.get("reason") not in ("missing_local_ticks", "early_tick_end"):
                continue
            inst_end_ns = (per_iid_bounds or {}).get(iid, (0, default_end_ns))[1]
            if inst_end_ns is None:
                inst_end_ns = now_limit_ns
            if inst_end_ns <= cutoff_end_ns:
                continue
            cov_end = (by_iid or {}).get(iid, (None, None))[1]
            if cov_end is None or cov_end < inst_end_ns:
                has_crypto_unarchived_tail_gap = True
                break
        if not has_crypto_unarchived_tail_gap:
            return None, None
    warning = t(
        "Recent 1-2 days do not have published daily trade archives yet; fetching via exchange REST pagination may take 10+ minutes. Truncate the end date to {date} to verify quickly using archived data.",
        date=archived_cutoff,
    )
    return archived_cutoff, warning


def _raise_tick_coverage_gap(
    tick_kind: str,
    start: str,
    end: str | None,
    gaps: list[dict[str, Any]],
    earliest_ns: int | None,
    *,
    allow_bar_fallback: bool = True,
    suggested_end: str | None = None,
    slow_tail_warning: str | None = None,
) -> None:
    suggested_start = pd.Timestamp(earliest_ns, unit="ns", tz="UTC").date().isoformat() if earliest_ns is not None else None
    exits: list[dict[str, Any]] = [
        {"id": "fill_missing_ticks", "label": t("Fetch missing real tick data from Market"), "action": "market.fetch"},
        {"id": "shrink_start", "label": t("Shrink start date to the earliest available real tick date"), "suggestedStart": suggested_start},
    ]
    if suggested_end:
        exits.append({
            "id": "truncate_to_archive",
            "label": t("Truncate to {date} (archived)", date=suggested_end),
            "suggestedEnd": suggested_end,
        })
    if allow_bar_fallback:
        exits.append({"id": "switch_to_bars_or_magnifier", "label": t("Switch back to bars or lower-timeframe magnifier mode")})
    msg = (
        t(
            "Real {kind} coverage is incomplete for the requested window ({start} to {end}). "
            "Choose to fetch missing real ticks, shrink the start date, or switch back to bars/magnifier.",
            kind=tick_kind,
            start=start[:10],
            end=(end or "latest")[:10],
        )
        if allow_bar_fallback
        else t(
            "Real {kind} coverage is incomplete for the requested window ({start} to {end}). "
            "Fetch missing real ticks or adjust the date range to continue.",
            kind=tick_kind,
            start=start[:10],
            end=(end or "latest")[:10],
        )
    )
    details: dict[str, Any] = {
        "code": "tick_coverage_gap",
        "eventMode": tick_kind,
        "requestedRange": {"start": start, "end": end},
        "suggestedStart": suggested_start,
        "gaps": gaps,
        "exits": exits,
    }
    if suggested_end:
        details["suggestedEnd"] = suggested_end
    if slow_tail_warning:
        details["slowTailWarning"] = slow_tail_warning
    raise ContractError(
        "no_data",
        msg,
        details=details,
        execution="not_started",
        effects="none",
    )


async def validate_real_tick_coverage(
    ctx: Any,
    instruments: list[dict[str, Any]],
    *,
    tick_kind: str,
    start: str,
    end: str | None = None,
    allow_auto_fill: bool = False,
    allow_bar_fallback: bool = True,
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Check real tick coverage before launching a tick backtest or verify_on_ticks; block gaps with explicit exits."""
    if tick_kind not in ("quotes", "trades"):
        return {"ok": True, "gaps": []}

    now_limit_ns = _now_utc_ns() if now_ns is None else int(now_ns)
    start_ns, end_ns, end_arg = _parse_coverage_request_bounds(start, end, now_limit_ns=now_limit_ns)
    clocks = await _fetch_coverage_clocks(ctx, instruments, start, end_arg)
    per_iid_bounds: dict[str, tuple[int, int | None]] = {}
    if clocks:
        for inst in instruments:
            iid = inst.get("instrumentId")
            cal_id = inst.get("calendarId")
            if iid and cal_id and cal_id in clocks:
                per_iid_bounds[iid] = _calendar_aligned_bounds(
                    clocks[cal_id],
                    start,
                    end_arg,
                    default_start_ns=start_ns,
                    default_end_ns=end_ns,
                    now_limit_ns=now_limit_ns,
                )

    symbols_req = [
        str(inst.get("instrumentId") or inst.get("symbol") or inst.get("displaySymbol"))
        for inst in instruments
        if inst.get("instrumentId") or inst.get("symbol") or inst.get("displaySymbol")
    ]
    by_iid = await _fetch_tick_coverage_map(ctx, symbols_req, tick_kind)
    gaps, earliest_ns = _evaluate_tick_gaps(
        instruments, by_iid, start_ns, end_ns, per_iid_bounds=per_iid_bounds or None
    )
    if gaps and not allow_auto_fill:
        suggested_end, slow_tail_warning = _crypto_archive_tail_suggestion(
            instruments,
            tick_kind,
            start,
            end,
            now_limit_ns,
            gaps=gaps,
            by_iid=by_iid,
            per_iid_bounds=per_iid_bounds or None,
            default_end_ns=end_ns,
        )
        _raise_tick_coverage_gap(
            tick_kind,
            start,
            end,
            gaps,
            earliest_ns,
            allow_bar_fallback=allow_bar_fallback,
            suggested_end=suggested_end,
            slow_tail_warning=slow_tail_warning,
        )
    return {"ok": True, "gaps": gaps}
