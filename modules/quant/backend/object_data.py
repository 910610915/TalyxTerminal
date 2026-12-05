"""A strategy's data settings become fixed Market bars, instrument terms and a venue, before the run starts.

Decomposed across cohesive sibling modules:
- `object_data_bars`: date/route/preflight checks and bar/price parquet writers
- `object_data_terms`: instrument trading terms, fee rules, venue construction, and stock session schemas
- `object_data_cfd`: CFD 3-tier execution data (`ticks` / `m1` / `bars`), FX triangulation, and FX rate freezing
- `object_data_freeze`: freeze summaries, symbol preflight/filtering, batch writers, and freeze cache restore/store
"""
from __future__ import annotations

import asyncio
import pickle
from datetime import UTC, datetime
from weakref import WeakValueDictionary

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from vocabulary.trading_day import trading_day_iso

from . import market_inputs as M
from . import research_inputs
from .materials import Materials, release
from .object_data_bars import (
    FIRST_DAY,
    ORDER,
    PERIOD_MS,
    PRICES_BATCH,
    bar_coverage,
    bar_type,
    check_range,
    check_routes,
    close_times,
    composite_bar_type,
    daily_annualization,
    day_label,
    day_ms,
    engine_bars,
    left_out,
    left_out_text,
    none_left,
    pending_daily_close,
    preflight,
    record_missing_bars,
    required_settings,
    resolve_series,
    resolve_text,
    route_name,
    routes,
    verified_routes,
    without_prices,
    write_strategy_input,
    yesterday,
)
from .object_data_cfd import (
    freeze_cfd_fx_rates,
    freeze_m1_bars,
    freeze_quote_files,
    prepare_cfd_artifacts,
    resolve_cfd_fx_pairs,
)
from .object_data_freeze import (
    build_prepare_summary,
    filter_usable_selections,
    frozen_lists,
    public_summary,
    restore_cached_freeze,
    select_and_preflight_symbols,
    store_cached_freeze,
    write_inputs_batches,
)
from .object_data_terms import (
    CAPITAL,
    RAW,
    SESSION_SCHEMA,
    TERMS_BATCH,
    assumed_fees,
    decimals,
    fees_for,
    instrument_terms,
    one_fee,
    session_table,
    shared_instrument,
    sized,
    stock_commission,
    stock_like,
    terms_series_for,
    trading_terms,
    venue_for,
)
from .teardown import cleanup

__all__ = [
    "CAPITAL",
    "FIRST_DAY",
    "M",
    "ORDER",
    "PERIOD_MS",
    "PRICES_BATCH",
    "RAW",
    "SESSION_SCHEMA",
    "TERMS_BATCH",
    "_freeze_locks",
    "_prepare_reusing",
    "assumed_fees",
    "bar_coverage",
    "bar_type",
    "check_range",
    "check_routes",
    "close_times",
    "composite_bar_type",
    "daily_annualization",
    "day_label",
    "day_ms",
    "decimals",
    "defaults",
    "engine_bars",
    "fees_for",
    "freeze_cfd_fx_rates",
    "freeze_m1_bars",
    "freeze_quote_files",
    "frozen_data",
    "frozen_lists",
    "instrument_terms",
    "left_out",
    "left_out_text",
    "none_left",
    "one_fee",
    "pending_daily_close",
    "preflight",
    "prepare",
    "prepare_reusing",
    "public_summary",
    "record_missing_bars",
    "required_settings",
    "research_inputs",
    "resolve_cfd_fx_pairs",
    "resolve_series",
    "resolve_text",
    "resolve_through",
    "resolve_until",
    "route_name",
    "routes",
    "session_table",
    "shared_instrument",
    "sized",
    "stock_commission",
    "stock_like",
    "terms_series_for",
    "trading_terms",
    "venue_for",
    "verified_routes",
    "without_prices",
    "write_strategy_input",
    "yesterday",
]


async def resolve_until(ctx, data, *, instruments=None, through=None):
    """Freeze Latest close on the selected calendars at Market's publication cutoffs.
    An explicit daily pool also waits for any late final bar. Fixed dates keep their requested range.
    `through` (ms) is when a strategy's signal inputs stop being current (library_inputs.signal_end): Latest close stops on that day (each
    calendar's own) when it is earlier, since after it the strategy has nothing new to act on. One before the start leaves the range as it
    is, and reading the signal then says it has no values in the period."""
    return (await resolve_through(ctx, data, instruments=instruments, through=through))[0]


async def resolve_through(ctx, data, *, instruments=None, through=None):
    """resolve_until, and whether the signal's day is the end it resolved to."""
    check_range(data)
    if data.get("until") != "latest":
        return data, False
    from .research_calendar import boundaries

    items = instruments if instruments else [symbol["instrument"] for symbol in data.get("symbols") or []]
    timeframe = data.get("timeframe") or "1d"
    coverage = await asyncio.gather(*(bar_coverage(ctx, item, timeframe) for item in items))
    days, signal_days, pending = [], [], []
    # Historical index members have individual membership windows; they need not all trade on the last day.
    daily_pool = timeframe == "1d" and not data.get("index")
    for calendar_id in sorted({item["calendarId"] for item in items}):
        group = [(item, row) for item, row in zip(items, coverage, strict=True) if item["calendarId"] == calendar_id]
        cutoff = (min if daily_pool else max)(M.milliseconds(row["publishedThrough"]) for _, row in group)
        scope = "continuous" if calendar_id == "24_7" else "regular"
        zone, found = await boundaries(ctx, calendar_id, timeframe, scope, cutoff - 20 * 86_400_000, cutoff)
        day_start = next((item.get("dayStart") for item, _ in group if item.get("dayStart")), None)
        if day_start is None and (calendar_id == "FX_24_5" or (calendar_id.startswith("mt5:") and zone == "America/New_York")):
            day_start = "17:00"
        closed = [(opened, closes) for opened, closes in found if closes <= cutoff]
        if through is not None:
            # The signal's day is that of the last bar opened by then: a value due on Saturday ends a weekday strategy on Friday.
            _, before = await boundaries(ctx, calendar_id, timeframe, scope, through - 20 * 86_400_000, through)
            opened = [start for start, _ in before if start <= through]
            signal_days.append(trading_day_iso(opened[-1] if opened else through, zone, day_start, unit="ms"))
        if closed:
            days.append(trading_day_iso(closed[-1][0], zone, day_start, unit="ms"))
            if daily_pool and len(closed) >= 2:
                previous = closed[-2][0]
                for item, row in group:
                    if row["status"] in {"not_stored", "behind", "updating"} and await pending_daily_close(ctx, item, previous, closed[-1]):
                        pending.append(trading_day_iso(previous, zone, day_start, unit="ms"))
                        break
    until = min([max(days) if days else yesterday(), *pending])
    if through is None:
        return {**data, "until": until, "untilLatest": True}, False
    # Settings that name no calendar yet (an index before its members are frozen) take the UTC day, as `yesterday` does.
    stop = max(signal_days) if signal_days else datetime.fromtimestamp(through / 1000, UTC).date().isoformat()
    stopped = stop < until and not (data.get("since") and stop < data["since"])
    return {**data, "until": stop if stopped else until, "untilLatest": True}, stopped


async def frozen_data(ctx, data, *, progress=None):
    """The data settings as a run takes them: the last day resolved, and for an index its members frozen and written into `symbols`. Returns (data, index or None)."""
    if not data.get("index"):
        return await resolve_until(ctx, data), None
    from .index_universe import freeze
    from .research_calendar import date_window

    first = yesterday() if data["until"] == "latest" else data["until"]
    start, end = await date_window(ctx, data["index"]["instrument"]["calendarId"], data["timeframe"], day_ms(data["since"], False), day_ms(first, True))
    index = await freeze(ctx, data["index"], start, end, progress=progress, timeframe=data["timeframe"])
    data = await resolve_until(ctx, data, instruments=index["instruments"])
    if data["until"] != first:
        start, end = await date_window(ctx, data["index"]["instrument"]["calendarId"], data["timeframe"], day_ms(data["since"], False), day_ms(data["until"], True))
        index = await freeze(ctx, data["index"], start, end, progress=progress, timeframe=data["timeframe"])
    return {**data, "symbols": [{"instrument": item} for item in index["instruments"]]}, index


async def prepare(ctx, settings, params_run_id, directory, *, report=None):
    """Freeze selections through Market, then prepare native input off the Host event loop."""
    report = report or (lambda *_args, **_kwargs: None)

    def member_progress(value):
        report(
            "names",
            value["done"],
            value["total"],
            [],
            waitingFor=value["waitingFor"],
            waitingUntil=value["waitingUntil"],
            # Market's bare task state ("running") is not a step; the step's own words stand then ("Checking names: 0 of 585")
            message=value["message"] if value.get("message") not in (None, "", "queued", "running", "pending") else None,
        )

    data, index = await frozen_data(ctx, settings["data"], progress=member_progress)
    required_settings(data)
    account, timeframe, fine = settings["account"], data["timeframe"], data.get("fillBars")
    since, until = day_ms(data["since"], False), day_ms(data["until"], True)
    selected, wanted, fine_ids, reference_ids, skipped = await select_and_preflight_symbols(
        ctx, data["symbols"], timeframe, fine, data.get("adjustment"), data.get("referencePrices", []), since, until, index, report, resolve_series_fn=resolve_series
    )

    def prices_progress(value):
        # Market fetches names (one item a name), then exports series (adjusted and raw prices: two a stock): two steps, two counts.
        report(value["step"], value["done"], value["total"], left_out(index, skipped), waitingFor=value["waitingFor"], waitingUntil=value["waitingUntil"])

    from .research_calendar import date_windows

    windows = await date_windows(ctx, [item["instrument"] for item in selected], timeframe, since, until)
    captured = await Materials(ctx).capture(
        {"market": {"selections": list(wanted.values()), "since": since, "until": until, "windows": windows, "allowEmpty": True, "progress": prices_progress}},
        params_run_id,
    )
    try:
        manifest = captured["manifest"]
        by_id = {item["series"]["seriesId"]: item for item in manifest["selections"]}
        usable = filter_usable_selections(selected, by_id, fine_ids, reference_ids, index, since, until, skipped)
        sources, terms, by_venue, writers, count = await write_inputs_batches(
            ctx, usable, by_id, fine_ids, reference_ids, windows, since, until, directory, index, skipped, report
        )
        if not sources:
            raise none_left(skipped, index)
        if index is not None:
            index["nativeInstruments"] = {item["nativeInstrument"]: item["marketInstrument"]["instrumentId"] for item in sources}
        exec_mode = (settings.get("run") or {}).get("executionMode") or "ticks"
        venues = venue_for(by_venue, account, execution_mode=exec_mode)
        assumed = assumed_fees(by_venue, account)
        annualization = await daily_annualization(ctx, sources, since, until)
        bar_types = [composite_bar_type(item["barType"], fine) if fine else item["barType"] for item in sources]
        summary = build_prepare_summary(timeframe, since, until, fine, usable, sources, count, skipped, assumed, len(data["symbols"]))
        cfd_sources = [item for item in sources if item["instrument"].get("marketType") == "cfd"]
        frozen_selections = dict(wanted)
        frozen_revisions = {item["series"]["seriesId"]: item["version"] for item in manifest["selections"]}
        quote_files, m1_bars_path, fx_rates, acct_ccy = await prepare_cfd_artifacts(
            ctx, cfd_sources, settings, account, timeframe, exec_mode, since, until, directory, params_run_id, frozen_selections, frozen_revisions
        )
        return {
            "barsPath": str(directory / "bars.parquet"),
            "pricesPath": str(directory / "prices.parquet"),
            "stockSessions": str(directory / "stock-sessions.parquet") if "stock-sessions" in writers else None,
            "quoteFiles": quote_files,
            "m1BarsPath": m1_bars_path,
            "fxRates": fx_rates,
            "instruments": terms,
            "venues": venues,
            "barTypes": bar_types,
            "annualization": annualization,
            "summary": summary,
            "sources": sources,
            "index": index,
            # what the freeze is of: every series (bars, CFD quotes, CFD 1m bars, CFD FX pairs) at the revision it was exported at,
            # and the index's members at theirs (prepare_reusing checks these)
            "frozen": {
                "until": until,
                "selections": list(frozen_selections.values()),
                "revisions": frozen_revisions,
                "research": [index["research"]] if index is not None else [],
                "executionMode": exec_mode if cfd_sources else None,
                "currency": acct_ccy,
            },
        }
    finally:
        await release(ctx, captured["references"], params_run_id)


_freeze_locks = WeakValueDictionary()


async def prepare_reusing(ctx, settings, params_run_id, directory, kept, *, report=None):
    async with _freeze_locks.setdefault(kept, asyncio.Lock()):
        return await _prepare_reusing(ctx, settings, params_run_id, directory, kept, report=report)


async def _prepare_reusing(ctx, settings, params_run_id, directory, kept, *, report=None):
    """`prepare`, unless the same settings were prepared before (`kept`, a folder of the data root named by them) and Market still has
    every series at the revision frozen then: that freeze is copied into the run's folder, and nothing is fetched, exported or arranged.
    The freeze of these settings is kept for the next run."""
    # Earlier freezes inferred the trading tick from observed prices (v1), wrote times as text and sessions as JSON (v2), kept no
    # revision of the index's members (v3), omitted CFD quoteFiles/m1BarsPath/fxRates (v4), omitted CFD open_ns/fxPairs (v5),
    # or omitted quotes/m1-bars/cfd-fx-rates revisions (v6): prepared again.
    stored = kept / "prepared-v7.pickle"
    found = await asyncio.to_thread(lambda: pickle.loads(stored.read_bytes())) if stored.is_file() else None
    if found is not None:
        frozen = found["frozen"]
        req_exec = (settings.get("run") or {}).get("executionMode") or "ticks"
        req_ccy = (settings.get("run") or {}).get("currency") or (settings.get("account") or {}).get("currency") or "USD"
        cfd_matches = frozen.get("executionMode") is None or (frozen.get("executionMode") == req_exec and frozen.get("currency") == req_ccy)
        current = await M.revisions(ctx, frozen["selections"], frozen["until"]) if cfd_matches else {}
        if (
            cfd_matches
            and all(current.get(key, {}).get("revision") == version for key, version in frozen["revisions"].items())
            and await research_inputs.unchanged(ctx, frozen["research"])
        ):
            restored, = await cleanup(asyncio.to_thread(restore_cached_freeze, found, kept, directory))
            if restored is not None:
                return restored
    prepared = await prepare(ctx, settings, params_run_id, directory, report=report)
    await cleanup(asyncio.to_thread(store_cached_freeze, prepared, directory, kept, stored.name))
    return prepared


async def defaults(ctx, settings):
    """What the run would use for each selected symbol's venue, fees and account before the settings override them."""
    data, account = settings["data"], settings["account"]
    required_settings(data)
    data, index = await frozen_data(ctx, data)
    required_settings(data)
    rows, resolved, currency = [], [], None
    for symbol in data["symbols"]:
        try:
            instrument, series = await resolve_series(ctx, symbol["instrument"], data["timeframe"], adjustment=data.get("adjustment"))
            availability = await preflight(ctx, instrument, series, since=None if index is not None else day_ms(data["since"], False))
        except ContractError as error:
            from .index_universe import MISSING_SERIES, exclude

            if index is None or error.code not in MISSING_SERIES:
                raise
            exclude(index, symbol["instrument"]["instrumentId"], index["since"], index["until"], "no_price_series")
            continue
        if data.get("referencePrices"):
            from .reference_prices import configure

            await configure(ctx, [{"marketInstrument": instrument, "series": series}], data["referencePrices"], since=day_ms(data["since"], False))
        resolved.append(instrument)
        currency = currency or instrument.get("quote") or instrument.get("currency")
        rows.append({
            "instrumentId": instrument["instrumentId"],
            "symbol": instrument["displaySymbol"],
            "venue": instrument["venueId"],
            "venueLabel": instrument["venueId"],
            "marketType": instrument["marketType"],
            "assetClass": instrument["assetClass"],
            "quote": instrument.get("quote") or instrument.get("currency"),
            "calendarId": instrument["calendarId"],
            "seriesId": series["seriesId"],
            "timeframe": series["timeframe"],
            "adjustment": series["adjustment"] if stock_like(instrument) else "raw",
            "history": availability,
        })
    if not resolved:
        raise ContractError("unavailable", t("No index members have price series in the selected range."), {"index": index})
    market_terms = await trading_terms(ctx, resolved)
    listed = [(item["displaySymbol"], market_terms[item["instrumentId"]]) for item in resolved]
    traded = [entry for entry, item in zip(listed, resolved, strict=True) if item["assetClass"] not in {"equity", "fund"} and item.get("marketType") != "cfd"]
    venues = ", ".join(sorted({item["venueId"] for item in resolved}))
    fee = one_fee(fees_for(venues, traded, account)) if traded else account.get("fee")
    market_fee = one_fee([terms["fees"] and {"maker": terms["fees"]["maker"], "taker": terms["fees"]["taker"]} for _, terms in traded])  # what Market alone gives
    for row in rows:
        term = market_terms[row["instrumentId"]]
        row["tradingTerms"] = term
        if "stock" in term:
            row["stockCommission"] = stock_commission(term["stock"], account)
    # Spot and stocks trade on cash accounts, which cannot go short; perpetuals and CFDs trade on margin accounts.
    blocked = [row["symbol"] for row in rows if row["marketType"] not in {"swap", "cfd"}]
    from .index_universe import summary

    return {
        "instruments": rows,
        **({"index": summary(index)} if index is not None else {}),
        "canShort": {"allowed": not blocked, "blockedBy": blocked},
        "account": {
            "currency": currency,
            "capital": account.get("capital", CAPITAL),
            "leverage": account.get("leverage", 1),
            "fee": fee,
            "defaults": {"capital": CAPITAL, "leverage": 1, "fee": market_fee or fee},
        },
    }
