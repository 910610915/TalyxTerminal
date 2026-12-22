"""Capture a research universe, raw bars and every selected auxiliary under one immutable id."""
from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import UTC, datetime
from typing import Any

import numpy as np
import pandas as pd
from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from ..native import capabilities as CAP
from . import market_inputs as M
from . import research_calendar, research_inputs
from .freeze_extras import freeze_auxiliaries
from .freeze_store import DataFreezeStore, digest, encoded
from .research_data import column_names, labels_of

EXTRA_KINDS = frozenset({"industry", "shares", "corporate_actions", "st", "limits", "funding", "fx"})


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
    frame = pd.DataFrame({
        "time": times, "openAt": opened, "closeAt": closes, "knownAt": known, "sessionDate": days,
        "label": dates if timeframe.endswith("d") else times, "instrumentId": inst["instrumentId"],
        "column": inst["column"], **{key: raw[key].astype("float64") for key in M.FIELDS},
        "turnover": raw["turnover"].astype("float64") if "turnover" in raw else np.nan,
        "mp": 1.0, "mv": 1.0,
    })
    from .materials import check_history
    check_history(frame, {"instrument": inst})
    return frame


def _apply_factors(frame, factors):
    """Only a known, effective action changes the price and split coordinates of adjacent decisions."""
    days = frame["sessionDate"].to_numpy()
    closes = frame["closeAt"].to_numpy()
    mp, mv = np.ones(len(days)), np.ones(len(days))
    for row in factors:
        split = float(row["splitFactor"])
        price = float(row["dividendFactor"])
        if not (np.isfinite(split) and split > 0 and np.isfinite(price) and price > 0):
            raise ContractError("invalid_input", t("Invalid corporate action adjustment factor on {date}.", date=row["exDate"]))
        first = max(np.searchsorted(days, row["exDate"]), np.searchsorted(closes, M.milliseconds(row["knownAt"])))
        if first < len(days):
            mp[:first] *= price / split
            mv[:first] /= split
    frame["mp"], frame["mv"] = mp, mv


def _membership(frame, intervals):
    days = frame["sessionDate"].to_numpy()
    mask = np.zeros(len(frame), dtype=bool)
    for row in intervals:
        active = (days >= row["start"]) & (frame["closeAt"].to_numpy() >= M.milliseconds(row["knownAt"]))
        if row["end"] is not None:
            active &= days <= row["end"]
        mask |= active
    return mask


class FreezeService:
    def __init__(self, ctx, store: DataFreezeStore, lists):
        self.ctx = ctx
        self.store = store
        self.lists = lists

    async def _universe(self, symbols, list_id, index, window):
        names = normalize_symbol_list(symbols)
        selection = normalize_index_spec(index)
        if sum(bool(value) for value in (names, list_id, selection)) != 1:
            raise ContractError("invalid_input", t("Specify exactly one of symbols, list or index."))
        members = None
        if list_id:
            names = normalize_symbol_list(self.lists.read(list_id)["members"])
        if selection:
            members = await research_inputs.read_pages(self.ctx, {**window, "data": "members", "index": selection})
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

    async def allocation_auxiliaries(self, start, end, allocation):
        """Pure strategy pools need a market clock even without comparison series."""
        clocks = {cal: await research_calendar.trading_sessions(self.ctx, cal, start, end)
                  for cal in allocation["strategyCalendars"]}
        info = {"coverage": {"start": start, "end": end}, "instruments": [], "revisions": {}, "calendars": clocks}
        request = {"start": start, "end": end}
        extras = await freeze_auxiliaries(self.ctx, [], info, request, "1d", strategy=None, allocation=allocation)
        committed = await asyncio.to_thread(self.store.write_freeze, fingerprint_payload=request, timeframe="1d",
                                            start_date=start, end_date=end, bars=pd.DataFrame(), info=info, extras=extras)
        return committed["freezeId"]

    async def freeze_bars(
        self, *, symbols=None, list_id=None, index=None, timeframe="1d", start: str,
        end=None, extras=None, call=None, strategy=None, allocation=None, export=True, by_code=False, signal=None,
    ) -> dict:
        requested_extras = sorted(set(extras or []))
        unknown = set(requested_extras) - EXTRA_KINDS
        if unknown:
            raise ContractError("invalid_input", t("Unsupported freeze extras: {items}", items=", ".join(sorted(unknown))))
        window = {"start": start, **({"end": end} if end else {}), "asOf": datetime.now(UTC).isoformat()}
        instruments, members = await self._universe(symbols, list_id, index, window)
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
        for pos, inst in enumerate(instruments):
            if call is not None:
                call.progress({"stage": "fetching_bars", "done": pos, "total": len(instruments),
                               "progress": pos / len(instruments)})
            iid, cal = inst["instrumentId"], inst["calendarId"]
            if cal not in clocks:
                listing_days = signal["filters"]["newListingDays"] if signal else 0
                clocks[cal] = await research_calendar.trading_sessions(
                    self.ctx, cal, first_day, last_day, listing_days=listing_days, intraday=timeframe != "1d",
                    include_next=signal is not None or strategy is not None)
            clock = clocks[cal]
            inst.update(timezone=clock["timezone"], dayStart=clock["dayStart"])
            bounds = research_calendar.window_ns(clock, start, end)
            series = M.price_series(inst, timeframe, False)
            raw, rev = await M.read_window(self.ctx, series, *bounds)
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
                _, daily = await M.read_window(self.ctx, M.price_series(inst, "1d", False), *bounds)
                revisions[iid]["daily"] = daily

        if not frames:
            raise ContractError("no_data", t("No bars were available from Market for the selected symbols and date range."),
                                {"dropped": dropped})
        # Market derives cash-dividend factors from daily prices. These must be materialized first.
        stocks = [inst["instrumentId"] for inst in used if inst["adjustmentEligible"]]
        factors = defaultdict(list)
        if stocks:
            result = await research_inputs.read_pages(self.ctx, {**window, "symbols": stocks, "data": "factors"})
            for row in result["rows"]:
                factors[row["instrumentId"]].append(row)
            for meta in result["coverage"]:
                revisions[meta["instrumentId"]]["factors"] = meta
            for iid, rows in factors.items():
                _apply_factors(frames[iid], rows)

        first = min(frame["sessionDate"].iat[0] for frame in frames.values())
        last = max(frame["sessionDate"].iat[-1] for frame in frames.values())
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
        if signal and "fx" not in requested_extras:
            from .allocation_prep import money

            if len({money(inst["currency"]) for inst in used}) > 1:
                requested_extras.append("fx")
        extra_data = await freeze_auxiliaries(self.ctx, requested_extras, info, window, timeframe,
                                             strategy=strategy, allocation=allocation)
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
        bars = await asyncio.to_thread(pd.concat, list(frames.values()), ignore_index=True)
        request = {"start": start, "end": end, "symbols": normalize_symbol_list(symbols),
                   "index": normalize_index_spec(index), "list": list_id, "byCode": by_code}
        committed = await asyncio.to_thread(self.store.write_freeze, fingerprint_payload=request, timeframe=timeframe,
                                            start_date=first, end_date=last, bars=bars, info=info, extras=extra_data,
                                            export=export)
        fid = committed["freezeId"]
        result = {"freezeId": fid, "coverage": coverage}
        if not export:
            return result
        with self.store.lease(fid):
            refs = {}
            for kind in requested_extras:
                name = committed["info"]["extras"][kind]["file"]
                refs[kind] = await self.ctx.hand_over(self.store.freeze_dir(fid) / name, name, move=False)
            path = await asyncio.to_thread(self.store.bars_path, fid)
            result.update(bars=await self.ctx.hand_over(path, "bars.parquet", move=False),
                          info=await self.ctx.hand_over(committed["infoPath"], "info.json", move=False),
                          extras=refs or None)
        return result
