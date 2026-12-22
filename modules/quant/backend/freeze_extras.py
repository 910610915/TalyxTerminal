"""Non-primary Market series and rules captured alongside the bars that use them."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta

import numpy as np
import pandas as pd
from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from vocabulary.instruments import MarketInstrument, market_data_series

from . import market_inputs as M
from . import research_calendar, research_inputs, strategy_settings
from .allocation_prep import money
from .research_data import labels_of


async def _terms(ctx, instruments, start, end):
    by_id = {}
    first_day = (date.fromisoformat(start[:10]) - timedelta(days=1 if len(start) != 10 else 0)).isoformat()
    last_day = (date.fromisoformat(end[:10]) + timedelta(days=2 if len(end) != 10 else 0)).isoformat()
    # Matching uses unadjusted prices. Supplying the exact series avoids
    # calculating and sending a second, independently adjusted price history.
    series = [{"instrumentId": inst["instrumentId"], "series": M.price_series(inst, "1d", False)}
              for inst in instruments]
    args = {"series": series, "allowMissingPrices": True, "start": start, "end": end}
    async for items in M.term_pages(ctx, args):
        for item in items:
            stock = item.get("stock")
            if stock:
                # Acquisition is a request timestamp. Only actual market facts identify a revision.
                stock.pop("acquiredAt", None)
                days = [s["sessionDate"] for s in stock["sessions"]]
                if days != sorted(set(days)) or (days and not first_day <= days[0] <= days[-1] <= last_day):
                    raise ContractError("conflict", t("Market returned inconsistent trading sessions."))
                # Prices live in the bar partition. Retain the execution terms and source digest.
                stock["sessions"] = [
                    {key: s[key] for key in ("sessionDate", "rawLower", "rawUpper", "rawReference",
                                              "rawPriceIncrement", "priceLimitEvidence")}
                    for s in stock["sessions"]
                ]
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


async def _perpetual(ctx, inst, bounds, timeframe, trigger, funding, extras, revisions):
    iid = inst["instrumentId"]
    if trigger in ("index", "mark"):
        series = M.price_series(inst, timeframe, False, price_basis=trigger)
        frame, revisions[trigger] = await M.read_window(ctx, series, *bounds)
        if frame.empty:
            raise ContractError("no_data", t("Market has no {basis} prices for {symbol}.", basis=trigger, symbol=inst["symbol"]))
        frame["time"] //= M.MS
        cols = ["time", "open", "high", "low", "close"]
        extras.setdefault(trigger, {})[iid] = frame[cols].to_dict("records")
    if not funding:
        return
    series = market_data_series(MarketInstrument.from_wire(inst), "funding_rate").to_dict()
    frame, revisions["funding"] = await M.read_window(ctx, series, *bounds)
    rows = [{"instrumentId": iid, "time": M.ms(row.time), "rate": float(row.rate),
             "intervalHours": float(row.intervalHours)} for row in frame.itertuples()]
    if rows:
        # Only a mark whose bar ended at settlement constitutes settlement evidence.
        series = M.price_series(inst, "1h", False, price_basis="mark")
        marks, revisions["settlementMarks"] = await M.read_window(ctx, series, bounds[0] - 3_600_000 * M.MS, bounds[1])
        by_time = {M.ms(r.closeTime): float(r.close) for r in marks.itertuples()}
        for row in rows:
            row["mark"] = by_time.get(row["time"])
    extras["funding"][iid] = rows


async def _daily(ctx, symbol, start, end, *, adjusted):
    inst = await M.resolve(ctx, symbol)
    clock = await research_calendar.trading_sessions(ctx, inst["calendarId"], start, end)
    lower, upper = research_calendar.window_ns(clock, start, end)
    series = M.price_series(inst, "1d", adjusted)
    frame, meta = await M.read_window(ctx, series, lower, upper)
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


async def _fx(ctx, codes, start, end):
    result = {}
    for code in sorted(codes - {"USD", ""}):
        # Prefer Dukascopy canonical FX symbols when available, then Yahoo =X conventions.
        # For CNH, fall back to CNY if no CNH pair exists in Market.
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
                data = await _daily(ctx, symbol, start, end, adjusted=False)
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
            pair = f"FX:{code}_USD"
            result[pair] = {**data, "invert": invert}
            break
        else:
            raise ContractError("no_data", t("No exchange rate is available for {code} and USD.", code=code))
    return result


async def freeze_auxiliaries(ctx, requested, info, window, timeframe, *, strategy, allocation):
    instruments = info["instruments"]
    stocks = [r["instrumentId"] for r in instruments if r["adjustmentEligible"]]
    first, last = info["coverage"]["start"], info["coverage"]["end"]
    extras = {kind: {} for kind in requested}
    if "limits" in extras:
        extras["limits"] = await _terms(ctx, instruments, window["start"], window.get("end") or last)
    for kind, data in (("corporate_actions", "actions"), ("industry", "classification"), ("shares", "shares"), ("st", "st")):
        if kind not in extras or not stocks:
            continue
        req = {**window, "data": data, "symbols": stocks}
        if kind == "shares":
            # Shares filings are sparse/quarterly; omit start so pre-window filings carry forward via as-of lookup.
            req.pop("start", None)
        material = await research_inputs.read_pages(ctx, req)
        for meta in material["coverage"]:
            info["revisions"][meta["instrumentId"]][kind] = meta
        if kind == "corporate_actions":
            extras[kind] = _actions(material["rows"], info["factors"])
        else:
            for row in material["rows"]:
                extras[kind].setdefault(row["instrumentId"], []).append(row)
    trigger = None
    benchmark, irx = [], False
    strategy_fx_codes: set[str] = set()
    if strategy is not None:
        market, run = strategy_settings.resolve(instruments, strategy)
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
        cfd_ccys = {
            money(val)
            for item in (extras.get("limits") or {}).values()
            for val in (
                (item.get("cfd") or {}).get("currencyMargin"),
                (item.get("cfd") or {}).get("currencyProfit"),
                (item.get("cfd") or {}).get("tickValueCurrency"),
            )
            if val
        }
        all_ccys = (inst_ccys | tax_ccys | cfd_ccys | ({acct_ccy} if acct_ccy else set())) - {""}
        if len(all_ccys) > 1:
            strategy_fx_codes = all_ccys
    for inst in instruments:
        if inst["marketType"] == "swap" and ("funding" in extras or "mark" in extras or trigger in ("mark", "index")):
            bounds = research_calendar.window_ns(info["calendars"][inst["calendarId"]], window["start"], window.get("end"))
            if "mark" in extras and trigger != "mark":
                await _perpetual(ctx, inst, bounds, timeframe, "mark", False, extras,
                                 info["revisions"][inst["instrumentId"]])
            await _perpetual(ctx, inst, bounds, timeframe, trigger, "funding" in extras, extras,
                             info["revisions"][inst["instrumentId"]])
    if allocation is not None:
        benchmark = allocation["benchmark"]
        irx = allocation["irx"]
        if allocation.get("strategyCalendars"):
            first = min(first, allocation["strategyStart"])
            last = max(last, allocation["strategyEnd"])
    prior = (date.fromisoformat(first) - timedelta(days=30)).isoformat()
    if irx:
        rate = await _daily(ctx, "^IRX", prior, last, adjusted=False)
        if not rate["rows"]:
            raise ContractError("no_data", t("Market has no ^IRX closes in this period"))
        extras["riskFree"] = {"^IRX": rate}
    if benchmark:
        extras["benchmark"] = {}
        for symbol in benchmark:
            try:
                data = await _daily(ctx, symbol, prior, last, adjusted=True)
            except (TimeoutError, ContractError) as exc:
                if isinstance(exc, ContractError) and exc.code not in ("not_found", "no_data", "unavailable", "source_unavailable", "rate_limited"):
                    raise
                data = {"rows": [], "problem": str(exc)}
            extras["benchmark"][symbol] = data
    inst_fx_codes = {money(inst.get("currency") or inst.get("quote")) for inst in instruments} - {""}
    need_fx = (
        "fx" in extras
        or allocation is not None
        or bool(strategy_fx_codes)
        or (strategy is not None and len(inst_fx_codes) > 1)
    )
    if need_fx:
        currencies = inst_fx_codes | strategy_fx_codes
        if allocation is not None:
            currencies.update(allocation["currencies"])
            currencies.discard("")
            if currencies == {allocation["base"]}:
                currencies.clear()
            elif currencies:
                currencies.add(allocation["base"])
        elif strategy is not None and len(currencies) == 1 and not strategy_fx_codes:
            currencies.clear()
        for data in extras.get("benchmark", {}).values():
            if data["rows"] and allocation is not None:
                ccy = money(data["instrument"].get("currency"))
                if ccy and ccy != allocation["base"]:
                    currencies.update((ccy, allocation["base"]))
        if currencies:
            extras["fx"] = await _fx(ctx, currencies, prior, last)
    return {kind: {"kind": kind, "byInstrument": values} for kind, values in extras.items()}
