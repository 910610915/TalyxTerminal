"""Strategy freeze pipeline helpers: public summaries, symbol preflight/filtering, batch writing, and cache restore/store."""
from __future__ import annotations

import asyncio
import json
import pickle
import re
import shutil
import time
from contextlib import ExitStack
from pathlib import Path

import pyarrow.parquet as pq
from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from . import market_inputs as M
from .materials import ExportFiles
from .object_data_bars import (
    left_out,
    none_left,
    preflight,
    resolve_series,
    write_strategy_input,
)
from .object_data_terms import TERMS_BATCH, stock_like, trading_terms
from .teardown import cleanup

CACHE_FILES = ("bars.parquet", "prices.parquet", "stock-sessions.parquet", "m1-bars.parquet", "cfd-fx-rates.parquet")


def frozen_lists(data):
    """What a strategy run froze beyond its record (`data` is the record's): each name's source (`sources`) and bars (`instruments`), and for an
    index its summary with the exclusions. They are kept in info.json beside the bars; the record keeps counts, so reading the runs stays cheap."""
    return json.loads(Path(data["infoPath"]).read_text(encoding="utf-8"))


def public_summary(value):
    """A run's data for one run's page and its readers: the record's part, with the names' bars and sources from info.json (each stock's
    engine evidence left out); the index's exclusions stay in that file (data.infoPath)."""
    if value is None:
        return None
    result = dict(value)
    if "infoPath" in value:
        lists = frozen_lists(value)
        result["instruments"] = lists["instruments"]
        result["sources"] = [{key: item for key, item in source.items() if key != "stock"} for source in lists["sources"]]
    if isinstance(value.get("funding"), dict) and value["funding"].get("gaps"):
        # Runs recorded before the gaps were kept in milliseconds hold nanoseconds, which exact JSON cannot carry.
        result["funding"] = {
            **value["funding"],
            "gaps": {
                name: [
                    [start // 1_000_000 if start > 10**16 else start, end // 1_000_000 if end > 10**16 else end, *rest]
                    for start, end, *rest in gaps
                ]
                for name, gaps in value["funding"]["gaps"].items()
            },
        }
    return result


async def select_and_preflight_symbols(ctx, symbols, timeframe, fine, adjustment, reference_prices, since, until, index, report, *, resolve_series_fn=resolve_series):
    selected, wanted, fine_ids, reference_ids, skipped = [], {}, {}, {}, []
    for position, symbol in enumerate(symbols):
        report("names", position, len(symbols), left_out(index, skipped))
        instrument = symbol["instrument"]
        try:
            instrument, series = await resolve_series_fn(ctx, instrument, timeframe, adjustment=adjustment)
            await preflight(ctx, instrument, series)
            item = {"instrument": instrument, "series": series}
            selected.append(item)
            wanted[series["seriesId"]] = item
            execution_tf = fine or timeframe
            if fine:
                fine_series = M.price_series(instrument, fine, stock_like(instrument) if adjustment is None else adjustment)
                await preflight(ctx, instrument, fine_series)
                wanted[fine_series["seriesId"]] = {"instrument": instrument, "series": fine_series}
                fine_ids[instrument["instrumentId"]] = fine_series["seriesId"]
            for basis in reference_prices:
                reference = M.price_series(instrument, execution_tf, False, price_basis=basis)
                wanted[reference["seriesId"]] = {"instrument": instrument, "series": reference}
                reference_ids.setdefault(instrument["instrumentId"], {})[basis] = reference["seriesId"]
        except ContractError as error:
            # A name Market cannot price is left out of the run and named in its data notes, for a list as for an index; a run fails only
            # when no name is left (as JoinQuant, RiceQuant and QuantConnect run a universe whose members lack data).
            from .index_universe import exclude

            selected = [item for item in selected if item["instrument"]["instrumentId"] != instrument["instrumentId"]]
            wanted = {key: item for key, item in wanted.items() if item["instrument"]["instrumentId"] != instrument["instrumentId"]}
            fine_ids.pop(instrument["instrumentId"], None)
            reference_ids.pop(instrument["instrumentId"], None)
            if index is not None:
                exclude(index, symbol["instrument"]["instrumentId"], since, until, "no_price_series", source_reason=error.message)
            skipped.append({"symbol": symbol["instrument"]["displaySymbol"], "reason": error.message, "code": error.code})
    if not selected:
        raise none_left(skipped, index)
    return selected, wanted, fine_ids, reference_ids, skipped


def filter_usable_selections(selected, by_id, fine_ids, reference_ids, index, since, until, skipped):
    usable = []
    for choice in selected:
        item = by_id[choice["series"]["seriesId"]]
        instrument = item["instrument"]
        needed = [item["series"]["seriesId"], *reference_ids.get(instrument["instrumentId"], {}).values()]
        if instrument["instrumentId"] in fine_ids:
            needed.append(fine_ids[instrument["instrumentId"]])
        missing = next((by_id[key] for key in needed if not by_id[key]["coverage"]["exportedRows"]), None)
        if missing is not None:
            problem = missing.get("problem")
            from .index_universe import exclude

            reason = problem["message"] if problem else t("Market has no prices in this period.")
            if index is not None:
                exclude(index, instrument["instrumentId"], since, until, "no_prices", source_reason=reason)
            skipped.append({"symbol": instrument["displaySymbol"], "reason": reason, "code": problem["code"] if problem else "no_data"})
            continue
        usable.append(item)
    if not usable:
        raise none_left(skipped, index)
    return usable


async def write_inputs_batches(ctx, usable, by_id, fine_ids, reference_ids, windows, since, until, directory, index, skipped, report):
    schedules = {}
    now = int(time.time() * 1000)
    directory.mkdir(parents=True, exist_ok=True)
    sources, terms, by_venue, writers = [], [], {}, {}
    has_cfd = any(
        item["instrument"].get("marketType") == "cfd"
        or str(item["instrument"].get("venueId") or "").lower().startswith("mt5:")
        for item in usable
    )
    count = 0
    with ExportFiles() as exports, ExitStack() as files:
        def write(name, table):
            if name not in writers:
                writers[name] = files.enter_context(pq.ParquetWriter(directory / f"{name}.parquet", table.schema))
            writers[name].write_table(table)

        for offset in range(0, len(usable), TERMS_BATCH):
            batch = usable[offset:offset + TERMS_BATCH]
            report("terms", offset, len(usable), left_out(index, skipped))
            market_terms = await trading_terms(
                ctx,
                [item["instrument"] for item in batch],
                selections=batch,
                since=since,
                until=until,
                allow_missing_prices=True,
                index=index,
                windows=windows,
                skipped=skipped,
                progress=lambda done: report("terms", offset + done, len(usable), left_out(index, skipped)),
            )
            for position, item in enumerate(batch, offset):
                instrument, series = item["instrument"], item["series"]
                instrument_id = instrument["instrumentId"]
                if instrument_id not in market_terms:
                    continue
                report("coverage", position, len(usable), left_out(index, skipped))
                key = (instrument["calendarId"], series["timeframe"], series["sessionScope"])
                if key not in schedules:
                    from .research_calendar import boundaries

                    schedules[key] = (await boundaries(ctx, *key, *windows[instrument_id]))[1]
                market = market_terms.pop(instrument_id)
                result, = await cleanup(asyncio.to_thread(
                    write_strategy_input, item, by_id, fine_ids, reference_ids, market, exports, write, index, now, schedules[key], has_cfd=has_cfd
                ))
                native, venue, source, rows = result
                terms.append(native)
                sources.append(source)
                by_venue.setdefault(venue, []).append((native, market, instrument["displaySymbol"]))
                count += rows
                report("inputs", position + 1, len(usable), left_out(index, skipped))
    return sources, terms, by_venue, writers, count


def build_prepare_summary(timeframe, since, until, fine, usable, sources, count, skipped, assumed, requested_count):
    summary = {
        "timeframe": timeframe,
        "since": since,
        "until": until,
        "adjustment": next((item["series"]["adjustment"] for item in usable if stock_like(item["instrument"])), "raw"),
        "rows": count,
        "skipped": skipped,
        "feeAssumed": assumed,
        "requested": requested_count,
        "traded": len(sources),
        "instruments": [
            {
                "id": item["nativeInstrument"],
                "symbol": item["instrument"]["displaySymbol"],
                "venue": item["instrument"]["venueId"],
                "marketType": item["instrument"]["marketType"],
                "rows": item["rows"],
                "version": item["version"],
                "range": item["coverage"]["exportedRange"],
                "missingBars": item["coverage"]["missingBars"],
            }
            for item in sources
        ],
        # Sessions of a chosen symbol Market has no prices for: the run went through them without a bar for that name.
        "gaps": [{"symbol": item["instrument"]["displaySymbol"], "days": item["coverage"]["missingDays"]} for item in sources if item["coverage"].get("missingDays")],
        # Names whose prices stop before the run ends: what they held was sold at their last close.
        "ended": [{"symbol": item["instrument"]["displaySymbol"], "at": item["coverage"]["endedAt"]} for item in sources if item["coverage"].get("endedAt")],
    }
    ranges = [source["tested"] for source in sources]
    summary["tested"] = {
        "start": min(r["start"] for r in ranges),
        "end": max(r["end"] for r in ranges),
        "bars": sum(r["bars"] for r in ranges),
        "timeframe": timeframe,
    }
    if fine:
        summary["fillBars"] = fine
    return summary


def restore_cached_freeze(found, kept, directory):
    from ..native.cfd_execution import freeze_quote_file

    directory.mkdir(parents=True, exist_ok=True)
    for name in CACHE_FILES:
        if (kept / name).is_file():
            shutil.copyfile(kept / name, directory / name)
    reused_quotes = None
    if found.get("quoteFiles"):
        reused_quotes = {}
        for native_id, cached_paths in found["quoteFiles"].items():
            safe = re.sub(r"[^A-Za-z0-9_.-]", "_", native_id)
            out_paths = []
            for p in cached_paths:
                src = kept / "quotes" / safe / Path(p).name
                if not src.is_file():
                    return None
                dst = freeze_quote_file(src, directory / "quotes" / safe / src.name)
                out_paths.append(str(dst))
            reused_quotes[native_id] = out_paths
    reused_fx = found.get("fxRates")
    if isinstance(reused_fx, dict) and reused_fx.get("path"):
        if not (directory / "cfd-fx-rates.parquet").is_file():
            return None
        reused_fx = {**reused_fx, "path": str(directory / "cfd-fx-rates.parquet")}
    reused_m1 = str(directory / "m1-bars.parquet") if found.get("m1BarsPath") and (directory / "m1-bars.parquet").is_file() else None
    if found.get("m1BarsPath") and reused_m1 is None:
        return None
    return {
        **found,
        "barsPath": str(directory / "bars.parquet"),
        "pricesPath": str(directory / "prices.parquet"),
        "stockSessions": str(directory / "stock-sessions.parquet") if found["stockSessions"] else None,
        "quoteFiles": reused_quotes,
        "m1BarsPath": reused_m1,
        "fxRates": reused_fx,
        "reused": True,
    }


def store_cached_freeze(prepared, directory, kept, stored_name):
    from ..native.cfd_execution import freeze_quote_file

    staging = kept.with_name(kept.name + ".new")
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    for name in CACHE_FILES:
        if (directory / name).is_file():
            shutil.copyfile(directory / name, staging / name)
    if prepared.get("quoteFiles"):
        for native_id, paths in prepared["quoteFiles"].items():
            safe = re.sub(r"[^A-Za-z0-9_.-]", "_", native_id)
            for p in paths:
                src = Path(p)
                if src.is_file():
                    freeze_quote_file(src, staging / "quotes" / safe / src.name)
    (staging / stored_name).write_bytes(pickle.dumps(prepared))
    shutil.rmtree(kept, ignore_errors=True)
    staging.rename(kept)
