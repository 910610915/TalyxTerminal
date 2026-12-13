"""Bar coverage, preflight, route checks, and parquet bar/price writers for strategy inputs."""
from __future__ import annotations

import re
import time
from datetime import UTC, date, datetime, timedelta

import numpy as np
import pandas as pd
import pyarrow as pa
from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from vocabulary.trading_day import trading_day_iso

from . import market_inputs as M
from .materials import plain, read_selection
from .object_data_terms import instrument_terms, session_table, stock_like

PERIOD_MS = {"m": 60_000, "h": 3_600_000, "d": 86_400_000}
FIRST_DAY = "1970-01-01"  # Market keeps nothing earlier: its times are non-negative nanoseconds
ORDER = ("1m", "5m", "15m", "30m", "1h", "4h", "1d")
PRICES_BATCH = 50  # names to one Market capture, so a long index reports its progress as it goes


def day_ms(value, end):
    moment = datetime.combine(date.fromisoformat(value), datetime.min.time(), UTC)
    return int(moment.timestamp() * 1000) + (86_400_000 - 1 if end else 0)


def yesterday(now_ms=None):
    """The last whole UTC day: the answer when nothing says which calendar the names follow."""
    now = int(time.time() * 1000) if now_ms is None else now_ms
    return datetime.fromtimestamp((now - 86_400_000) / 1000, UTC).date().isoformat()


def check_range(data):
    """The one date range data settings may name, when they are saved and when a run reads them: from 1970-01-01 up to today."""
    latest_day = (datetime.now(UTC).date() + timedelta(days=1)).isoformat()
    for key, label in (("since", "The start date"), ("until", "The end date"), ("heldOutFrom", "The held-out start")):
        value = data.get(key)
        if isinstance(value, str) and value != "latest" and value < FIRST_DAY:
            raise ContractError(
                "invalid_input",
                t("{label} {value} is before {FIRST_DAY}; Market keeps no data from before 1970. Choose {FIRST_DAY} or later.", label=label, value=value, FIRST_DAY=FIRST_DAY),
                {"field": key, "earliest": FIRST_DAY},
            )
        if key == "until" and isinstance(value, str) and value != "latest" and value > latest_day:
            raise ContractError(
                "invalid_input",
                t("The end date {value} is in the future. Choose today or an earlier date, or use Latest close.", value=value),
                {"field": key, "latest": latest_day},
            )


async def bar_coverage(ctx, instrument, timeframe):
    """Market's source status and publication cutoff for the requested bar size."""
    items = await M.coverage(ctx, [instrument], "bars")
    daily = timeframe.endswith(("d", "w", "M"))  # a source declares one delay for its daily periods and one for its intraday ones
    return next((item for item in items if item["timeframe"] == timeframe), None) or next(
        item for item in items if item["timeframe"] and item["timeframe"].endswith(("d", "w", "M")) == daily
    )


async def pending_daily_close(ctx, instrument, previous, latest):
    """Market leaves a late final session unfetched when the preceding bar exists. Confirm that tail at the source."""
    opened, closed = latest
    page = plain(await ctx.call("market.read_series", {
        "instrumentId": instrument["instrumentId"],
        "series": M.price_series(instrument, "1d", False),
        "start": M.ns(previous),
        "end": M.ns(closed),
        "limit": 2,
        "fill": "await",
    }))
    problem = page["fill"]["problem"]
    if problem:
        raise ContractError(problem["code"], problem["message"], problem)
    times = page["columns"]["time"]
    return M.ns(previous) in times and M.ns(opened) not in times and any(
        gap["reason"] == "not_fetched" and int(gap["start"]) <= opened * M.MS < int(gap["end"]) for gap in page["gaps"]
    )


def day_label(milliseconds):
    return datetime.fromtimestamp(milliseconds / 1000, UTC).strftime("%Y-%m-%d %H:%M")


def required_settings(data):
    for key, message in (
        ("symbols", "Choose at least one symbol in the data settings."),
        ("timeframe", "Choose a bar period in the data settings."),
        ("since", "Choose a start date in the data settings."),
        ("until", "Choose an end date in the data settings."),
    ):
        if not data.get(key) and not (key == "symbols" and data.get("index")):
            raise ContractError("invalid_input", message, {"field": key})


async def resolve_text(ctx, text):
    """Resolve Market's standard listing or venue-contract notation."""
    return await M.resolve(ctx, text)


async def resolve_series(ctx, instrument, timeframe, *, adjustment=None, environment="production"):
    instrument = await M.current(ctx, instrument)
    return instrument, M.price_series(instrument, timeframe, adjustment if adjustment is not None else stock_like(instrument))


async def verified_routes(ctx, instrument):
    return routes(await M.coverage(ctx, [instrument], "bars"))


def routes(rows):
    """The bar sizes Market can build from the periods its source declares."""
    periods = {period for row in rows for period in row["available"]["periods"]}

    def supported(wanted):
        def minutes(value):
            match = re.fullmatch(r"(\d+)(m|h|d)", value)
            return int(match[1]) * {"m": 1, "h": 60, "d": 1440}[match[2]] if match else None

        target = minutes(wanted)
        return any(minutes(base) and (base.endswith("d") == wanted.endswith("d")) and target % minutes(base) == 0 for base in periods)

    return [period for period in ORDER if supported(period)]


def route_name(instrument, timeframe):
    kind = {"swap": "perpetual", "spot": "spot", "future": "future"}.get(instrument["marketType"], instrument["marketType"])
    return f"{instrument['venueId']} {instrument['displaySymbol']} {kind} {timeframe}"


async def check_routes(ctx, instruments, *timeframes):
    for instrument in instruments:
        available = await verified_routes(ctx, instrument)
        for timeframe in timeframes:
            if timeframe not in available:
                raise ContractError(
                    "unsupported",
                    t("{instrument} history is not available in Market.", instrument=route_name(instrument, timeframe)),
                    {"instrumentId": instrument["instrumentId"], "timeframe": timeframe},
                )


async def preflight(ctx, instrument, series, *, since=None, environment="production", realtime=False):
    rows = await M.coverage(ctx, [instrument], "bars" if series["capability"] == "ohlcv" else series["capability"])
    candidates = [row for row in rows if row["capability"] == series["capability"]]
    if not candidates or series["timeframe"] not in routes(rows):
        raise ContractError(
            "unsupported",
            t("{displaySymbol}: Market has no {timeframe} {capability} history.", displaySymbol=instrument["displaySymbol"], timeframe=series["timeframe"], capability=series["capability"]),
        )
    row = next((item for item in candidates if item["timeframe"] == series["timeframe"]), candidates[0])
    earliest = row["available"]["earliest"]
    earliest_date = None
    lower_bound = M.milliseconds(earliest) if earliest is not None else None
    if since is not None and earliest is not None and series["timeframe"].endswith("d"):
        moment = datetime.fromtimestamp(M.milliseconds(earliest) / 1000, UTC)
        page = plain(await ctx.call("market.calendar.sessions", {
            "calendarId": instrument["calendarId"],
            "startDate": moment.date().isoformat(),
            "endDate": moment.date().isoformat(),
        }))
        if page["timezone"] is not None:
            earliest_date = trading_day_iso(M.milliseconds(earliest), page["timezone"], page.get("dayStart"), unit="ms")
            lower_bound = day_ms(earliest_date, False)
    if since is not None and lower_bound is not None and since < lower_bound:
        reason = f"{instrument['displaySymbol']}: Market history starts on {day_label(M.milliseconds(earliest))} UTC."
        detail = {"earliestAt": M.milliseconds(earliest), "reason": reason, "instrumentId": instrument["instrumentId"]}
        if earliest_date is not None:
            detail["earliestDate"] = earliest_date
        raise ContractError("history_unavailable", reason, detail)
    if realtime and row["available"]["live"] == "none":
        raise ContractError("unsupported", t("{displaySymbol}: Market has no live {capability} data.", displaySymbol=instrument["displaySymbol"], capability=series["capability"]))
    return row


async def close_times(ctx, instrument, series, times):
    """Exact exchange closes; only continuous bars have a fixed elapsed period."""
    if instrument["calendarId"] == "24_7":
        return (times + int(series["timeframe"][:-1]) * PERIOD_MS[series["timeframe"][-1]]) * 1_000_000
    from .research_calendar import boundaries

    _zone, found = await boundaries(ctx, instrument["calendarId"], series["timeframe"], series["sessionScope"], int(times.min()), int(times.max()))
    closed = dict(found)
    missing = [int(value) for value in times if int(value) not in closed]
    if missing:
        raise ContractError("unavailable", t("{displaySymbol}: Market calendar has no close for bar {missing}", displaySymbol=instrument["displaySymbol"], missing=missing[0]))
    return times.map(closed) * 1_000_000


def bar_type(terms_id, timeframe):
    step, unit = int(timeframe[:-1]), timeframe[-1]
    return f"{terms_id}-{step}-" + {"m": "MINUTE", "h": "HOUR", "d": "DAY"}[unit] + "-LAST-EXTERNAL"


def composite_bar_type(signal, fine):
    """The signal bar built inside the engine from the fine bars, e.g. BTCUSDT-PERP.OKX-1-HOUR-LAST-INTERNAL@5-MINUTE-EXTERNAL."""
    step, unit = int(fine[:-1]), fine[-1]
    return signal.removesuffix("-EXTERNAL") + "-INTERNAL@" + f"{step}-" + {"m": "MINUTE", "h": "HOUR", "d": "DAY"}[unit] + "-EXTERNAL"


async def daily_annualization(ctx, selections, since, until):
    """Days per year of the selected instruments' trading calendar, counted by Market (the longest when they differ): the basis equity statistics are annualized on."""
    from .research_calendar import annualization, date_boundaries

    counted = []
    for calendar, scope in sorted({(item["instrument"]["calendarId"], item["series"]["sessionScope"]) for item in selections}):
        _zone, found = await date_boundaries(ctx, calendar, "1d", scope, since, until)
        counted.append(annualization(found, since, until))
    return max(counted)


def left_out(index, skipped):
    """The names left out so far, as the run's progress lists them: Market refused them or has no prices for them."""
    names = [row["symbol"] for row in skipped] + [row["symbol"] for row in (index or {}).get("exclusions") or []]
    return list(dict.fromkeys(name for name in names if name))


def none_left(skipped, index):
    """The run's failure when no name is left: each name with Market's reason (the first five)."""
    named = without_prices(skipped)
    return ContractError("no_data", t("No name has prices for this run: {named}", named=named) if named else t("No name has prices for this run."), {"index": index})


def without_prices(skipped, shown=5):
    """The names a run left out with Market's reason, the first `shown` of them: "AAA: reason; BBB 2024-06-14: reason; and 3 more" (a reason
    that names its symbol is not prefixed with it again)."""
    def one(row):
        symbol = row.get("symbol") or row.get("ticker")
        return row["reason"] if symbol in row["reason"] else t("{symbol}: {reason}", symbol=symbol, reason=row["reason"])

    named = "; ".join(one(row) for row in skipped[:shown])
    return t("{named}; and {count} more", named=named, count=len(skipped) - shown) if len(skipped) > shown else named


def left_out_text(skipped, total):
    """The run's data note for the names it left out: "3 of 300 names have no prices: …"."""
    return t("{count} of {total} names have no prices: {details}", count=len(skipped), total=total, details=without_prices(skipped))


def engine_bars(selection, exports):
    """A selection's bars for the engine. Market adjusts share volume by float split ratios (a 3-for-2 split, or a
    spin-off the source records as a split, leaves fractions); the equity simulator counts whole shares, clamping
    positive pre-reverse-split volumes to at least 1 share so low-volume bars do not round to zero. Market emits
    crypto perpetual OHLCV volume in base currency; only convert when a selection explicitly declares contracts."""
    found = read_selection(selection, exports)
    from .materials import check_history
    check_history(found, selection)
    instrument = selection["instrument"]
    if stock_like(instrument):
        vol = found["volume"]
        found["volume"] = np.where(vol > 0, np.maximum(1.0, np.rint(vol)), 0.0)
    elif instrument.get("marketType") == "swap":
        unit = (selection.get("units") or {}).get("volume")
        multiplier = instrument.get("contractMultiplier")
        if unit == "contracts" and multiplier:
            found["volume"] = found["volume"] * float(multiplier)
    return found


def record_missing_bars(index, item, frame, now, schedule):
    expected = np.asarray([opened for opened, closed in schedule if closed <= now], dtype=np.int64)
    absent = expected[~np.isin(expected, frame["time"].to_numpy())]
    item["coverage"]["missingBars"] = int(len(absent))
    if index is None:
        # Sessions after the name's last bar are not gaps: its prices end there (delisted, or the source has none after), and the backtest
        # sells what it holds at that bar's close.
        last = int(frame["time"].max())
        if len(expected) and last < int(expected[-1]):
            item["coverage"]["endedAt"] = int(frame["closeAt"].max())  # its last close
        item["coverage"]["missingDays"] = [time.strftime("%Y-%m-%d", time.gmtime(int(opened) / 1000)) for opened in absent if opened < last]
    else:
        from .index_universe import check_prices

        check_prices(index, item, frame, now, schedule)


def write_strategy_input(selection, by_series, fine_ids, reference_ids, market, exports, write, index, now, schedule, *, has_cfd=False):
    instrument, series = selection["instrument"], selection["series"]
    raw = engine_bars(selection, exports)
    record_missing_bars(index, selection, raw, now, schedule)
    currency = instrument.get("quote") or instrument.get("currency")
    execution_venue = "SIM_" + currency if stock_like(instrument) else None
    terms, venue = instrument_terms(instrument, raw, market, execution_venue=execution_venue)
    if stock_like(instrument):
        sessions = terms["stock"].pop("sessions")
        if series["timeframe"] == "1d":
            by_close = pd.DataFrame(sessions, columns=["closeAt", "adjustedOHLC"]).set_index("closeAt").reindex(raw["closeAt"].to_numpy())
            expected = np.asarray(by_close["adjustedOHLC"].to_list(), dtype=float)
            actual = raw[["open", "high", "low", "close"]].to_numpy()
            if expected.shape != actual.shape or not np.allclose(actual, expected, rtol=0, atol=1e-8, equal_nan=False):
                raise ContractError("conflict", t("{displaySymbol}: adjusted history changed during capture.", displaySymbol=instrument["displaySymbol"]))
        write("stock-sessions", session_table(terms["id"], sessions))
    kind = bar_type(terms["id"], series["timeframe"])
    engine_selection = by_series[fine_ids[instrument["instrumentId"]]] if instrument["instrumentId"] in fine_ids else selection
    engine = raw if engine_selection is selection else engine_bars(engine_selection, exports)
    engine_kind = bar_type(terms["id"], engine_selection["series"]["timeframe"])
    out = M.decimal_columns(engine)
    out["instrument"], out["barType"] = terms["id"], engine_kind
    out["ts_event"], out["ts_init"] = engine["closeNs"].astype("int64").to_numpy(), engine["knownNs"].astype("int64").to_numpy()
    if has_cfd or terms["type"] == "cfd":
        out["spread"] = (
            engine["spread"].astype(float).to_numpy()
            if terms["type"] == "cfd" and "spread" in engine.columns
            else np.full(len(engine), np.nan, dtype=float)
        )
        if engine_selection["series"]["timeframe"] == "1m":
            out["open_ns"] = engine["time"].astype("int64").to_numpy() * 1_000_000
    for basis, reference_id in reference_ids.get(instrument["instrumentId"], {}).items():
        reference = read_selection(by_series[reference_id], exports).set_index("closeNs")
        needed = engine["closeNs"]
        if not needed.isin(reference.index).all():
            raise ContractError("history_gap", t("{displaySymbol}: missing {upper} reference candles.", displaySymbol=instrument["displaySymbol"], upper=basis.upper()))
        matched = reference.loc[needed].reset_index(drop=True)
        values = M.decimal_columns(matched, fields=M.FIELDS[:4])
        for field in ("open", "high", "low", "close"):
            out[basis + "_" + field] = values[field].to_numpy()
    write("bars", pa.Table.from_pandas(out, preserve_index=False))
    from .research_data import labels_of

    zone, day_start = terms["timezone"], terms["dayStart"]
    price = raw.assign(instrument=terms["id"], label=labels_of(raw["time"], series["timeframe"], zone, day_start=day_start))[
        ["instrument", "time", "label", "knownAt", *M.FIELDS]
    ]
    write("prices", pa.Table.from_pandas(price, preserve_index=False))
    from .research_calendar import label_of

    tested = {
        "start": M.timestamp(label_of(int(raw["time"].min()), series["timeframe"], zone, day_start=day_start))[:10],
        "end": M.timestamp(label_of(int(raw["time"].max()), series["timeframe"], zone, day_start=day_start))[:10],
        "bars": len(raw),
        "timeframe": series["timeframe"],
    }
    source = {
        "tested": tested,
        "instrument": instrument,
        "marketInstrument": instrument,
        "series": series,
        "nativeInstrument": terms["id"],
        "barType": kind,
        "version": selection["version"],
        "source": selection["source"],
        "coverage": selection["coverage"],
        "units": {"time": "unix_ms", "volume": "shares" if stock_like(instrument) else "base"},
        "timeSemantics": {"eventTime": "closeTime", "availability": "knownAt"},
        "rows": len(raw),
    }
    if stock_like(instrument):
        source["stock"] = terms["stock"]
    if "cfd" in terms:
        source["cfd"] = terms["cfd"]
    return terms, venue, source, len(out)
