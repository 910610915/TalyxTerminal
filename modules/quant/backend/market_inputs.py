"""Market 2.0 identities, series and clocks at Quant's input boundary."""
from __future__ import annotations

import asyncio

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from vocabulary.instruments import MarketInstrument, ohlcv_series

from .materials import plain
from .public_settings import milliseconds
from .public_settings import timestamp as timestamp

MS = 1_000_000
FIELDS = ("open", "high", "low", "close", "volume")
COVERAGE_BATCH_SIZE = 25


def ns(milliseconds):
    return str(int(milliseconds) * MS)


def before_ns(milliseconds):
    """A backward cursor is exclusive; include the final millisecond."""
    return str((int(milliseconds) + 1) * MS)


def ms(nanoseconds):
    return int(nanoseconds) // MS


def _merge_ms_spans(spans: list[tuple[int, int]]) -> list[list[int]]:
    if not spans:
        return []
    ordered = sorted(spans, key=lambda pair: (pair[0], pair[1]))
    merged: list[list[int]] = [[ordered[0][0], ordered[0][1]]]
    for s, e in ordered[1:]:
        if s <= merged[-1][1]:
            if e > merged[-1][1]:
                merged[-1][1] = e
        else:
            merged.append([s, e])
    return merged


def spans_ns_to_ms(raw_spans) -> list[list[int]]:
    """Convert Market UTC nanosecond string ``TimeRange`` objects into conservative merged ``[start_ms, end_ms]`` pairs.

    Uses inner-containment rounding (ceil start, floor end) so sub-millisecond boundary
    fractions never overstate coverage for half-open ``[bar_open, bar_close)`` bars.
    """
    if not raw_spans:
        return []
    pairs: list[tuple[int, int]] = []
    for item in raw_spans:
        raw_s = raw_e = None
        if isinstance(item, dict):
            raw_s, raw_e = item.get("start"), item.get("end")
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            raw_s, raw_e = item[0], item[1]
        if raw_s is None or raw_e is None:
            continue
        s_val, e_val = int(raw_s), int(raw_e)
        # Distinguish ns epoch (>= 10**14) vs already-ms epoch
        if abs(s_val) >= 10**14 or abs(e_val) >= 10**14 or (isinstance(item, dict) and item.get("unit") == "ns"):
            s_ms = (s_val + MS - 1) // MS
            e_ms = e_val // MS
        else:
            s_ms, e_ms = s_val, e_val
        if e_ms > s_ms:
            pairs.append((int(s_ms), int(e_ms)))
    return _merge_ms_spans(pairs)


def source_segments_ns_to_ms(raw_segments) -> list[dict]:
    """Convert Market ``SourceSegment`` entries from UTC ns strings into ms-bounded dicts."""
    if not raw_segments:
        return []
    out: list[dict] = []
    for seg in raw_segments:
        if not isinstance(seg, dict):
            continue
        raw_s, raw_e = seg.get("start"), seg.get("end")
        if raw_s is None or raw_e is None:
            continue
        s_val, e_val = int(raw_s), int(raw_e)
        s_ms = (s_val + MS - 1) // MS if abs(s_val) >= 10**14 else s_val
        e_ms = e_val // MS if abs(e_val) >= 10**14 else e_val
        if e_ms <= s_ms:
            continue
        item = {
            "startMs": int(s_ms),
            "endMs": int(e_ms),
            "sourceId": str(seg.get("sourceId") or ""),
            "granularity": str(seg.get("granularity") or ""),
        }
        if seg.get("sourceTimeframe") is not None:
            item["sourceTimeframe"] = str(seg["sourceTimeframe"])
        out.append(item)
    return out


async def lookup(ctx, key, values, *, include_codes=False):
    """The full batch, in input order. The public action pages whole instrument records."""
    items = []
    for start in range(0, len(values), 500):
        batch = values[start:start + 500]
        request = {key: batch, "limit": 500}
        if include_codes:
            request["include"] = ["codes"]
        seen = 0
        while True:
            page = plain(await ctx.call("market.instruments.get",request))
            seen += len(page["items"])
            items.extend(page["items"])
            cursor = page["nextCursor"]
            if cursor is None and seen == len(batch):
                break
            if not page["items"] or cursor != str(seen) or seen >= len(batch):
                raise ContractError("conflict", t("Market returned an incomplete instrument list."))
            request["cursor"] = cursor
    return items


def require_match(item):
    if item["status"] == "ambiguous":
        raise ContractError("ambiguous", t("Qualify the symbol {symbol}.", symbol=item['symbol']), {"symbol": item["symbol"], "candidates": item["candidates"]})
    if item["status"] == "not_found":
        raise ContractError("not_found", t("Market cannot identify {symbol}.", symbol=item['symbol']), {"symbol": item["symbol"]})
    return item


async def symbol_items(ctx, symbols):
    return [require_match(item) for item in await lookup(ctx, "symbols", symbols)] if symbols else []


async def saved_items(ctx, records):
    """Preserve an object's original identities when its data directory or an exchange code changes."""
    if not records:
        return []
    found = await lookup(ctx, "symbols", [record["instrumentId"] for record in records])
    missing = [index for index, item in enumerate(found) if item["status"] == "not_found"]
    if missing:
        accepted = await lookup(ctx, "records", [records[index] for index in missing])
        for index, item in zip(missing, accepted, strict=True):
            found[index] = item
    return [require_match(item) for item in found]


async def resolve(ctx, text):
    return (await symbol_items(ctx, [text]))[0]["instrument"]


async def current(ctx, instrument):
    return (await saved_items(ctx, [instrument]))[0]["instrument"]


def price_series(instrument, timeframe, adjusted, *, price_basis="last"):
    adjustment = {True: "split_dividend", False: "raw", "adjusted": "split_dividend"}.get(adjusted, adjusted)
    if not instrument["adjustmentEligible"]:
        adjustment = "not_applicable"
    return ohlcv_series(MarketInstrument.from_wire(instrument), timeframe, price_basis=price_basis,
                        adjustment=adjustment, adjustment_anchor="latest" if adjustment in {"split", "split_dividend"} else None).to_dict()


async def revisions(ctx, selections, until, *, source=None):
    """The effective read revision includes corporate actions, unlike coverage."""
    gate = asyncio.Semaphore(8)

    async def one(selection):
        async with gate:
            req = {
                "instrumentId": selection["instrument"]["instrumentId"],
                "series": selection["series"],
                "end": ns(until),
                "limit": 1,
                "fill": "none",
            }
            if source:
                req["source"] = source
            page = plain(await ctx.call("market.read_series", req))
            return selection["series"]["seriesId"], {"revision": page["revision"], "source": page["source"]}
    return dict(await asyncio.gather(*(one(item) for item in selections)))


def stock_times(value):
    """Convert the stock material once, at the wire boundary. Decimal strings stay exact."""
    if "stock" not in value:
        return value
    stock = dict(value["stock"])
    if "acquiredAt" in stock:
        stock["acquiredAt"] = milliseconds(stock["acquiredAt"])
    stock["sessions"] = [{**row, "openAt": milliseconds(row["openAt"]), "closeAt": milliseconds(row["closeAt"])} for row in stock["sessions"]]
    if "corporateActions" in stock:
        stock["corporateActions"] = [{**row, "effectiveTime": milliseconds(row["effectiveTime"]),
                                      "publishedAt": milliseconds(row["publishedAt"]) if row["publishedAt"] is not None else None}
                                     for row in stock["corporateActions"]]
    return {**value, "stock": stock}


async def term_pages(ctx, request):
    """Whole instruments are indivisible. Verify each page before handing it to a consumer."""
    ids = request["symbols"] if "symbols" in request else [x["instrumentId"] for x in request["series"]]
    position = 0
    while position < len(ids):
        page = plain(await ctx.call("market.instruments.terms", {
            **request, "limit": 500, **({"cursor": str(position)} if position else {})}))
        items = page["items"]
        stop = position + len(items)
        if (not items or [x["instrumentId"] for x in items] != ids[position:stop]
                or page["nextCursor"] != (str(stop) if stop < len(ids) else None)):
            raise ContractError("conflict", t("Market returned incomplete or misaligned trading terms."))
        yield items
        position = stop


def decimal_scale(column):
    """Find the decimal places in Arrow's shortest float text, including exponents."""
    import pyarrow as pa
    import pyarrow.compute as pc

    text = pc.cast(column, pa.string())
    parsed = pc.extract_regex(text, r"^-?\d+(?:\.(?P<fraction>\d+))?(?:[eE](?P<exponent>[+-]?\d+))?$")
    fraction = pc.fill_null(pc.struct_field(parsed, "fraction"), "")
    exponent = pc.fill_null(pc.struct_field(parsed, "exponent"), "")
    exponent = pc.if_else(pc.equal(exponent, ""), "0", exponent)
    places = pc.subtract(pc.utf8_length(fraction), pc.cast(exponent, pa.int32()))
    return max(0, pc.max(places).as_py() or 0)


def decimal_columns(frame, fields=FIELDS):
    """Vectorized fixed-point strings, no per-cell Python Decimal conversion."""
    import pyarrow as pa
    import pyarrow.compute as pc

    arrays = {}
    for name in fields:
        column = pa.array(frame[name], type=pa.float64(), from_pandas=True)
        if column.null_count or not pc.all(pc.is_finite(column)).as_py():
            raise ContractError("invalid_input", t("Market input contains missing or nonfinite {name}.", name=name))
        scale = decimal_scale(column)
        text = pc.cast(pc.cast(column, pa.decimal128(38, scale)), pa.string())
        parts = pc.extract_regex(text, r"^(?P<sign>-?)(?P<whole>\d+)(?:\.(?P<fraction>\d+))?E(?P<exponent>-\d+)$")
        exponent = pc.struct_field(parts, "exponent")
        # Decimal's display also uses E for tiny values. Expand each exponent group in Arrow.
        for value in pc.unique(exponent).to_pylist():
            if value:
                fixed = pc.binary_join_element_wise(pc.struct_field(parts, "sign"),
                    "0." + "0" * (-int(value) - 1), pc.struct_field(parts, "whole"),
                    pc.struct_field(parts, "fraction"), "")
                text = pc.if_else(pc.fill_null(pc.equal(exponent, value), False), fixed, text)
        arrays[name] = text
    return pa.table(arrays).to_pandas()



def _window_page(page, lower, upper, *, allow_duplicate_times: bool = False):
    import numpy as np
    import pandas as pd

    frame = pd.DataFrame({k: v for k, v in page["columns"].items() if v is not None})
    if "time" not in frame.columns or frame.empty:
        if page["range"] is not None:
            raise ContractError("conflict", t("Market reported a range without observations."))
        return frame
    times = frame["time"].to_numpy(dtype="int64")
    if len(times):
        first, last = int(times[0]), int(times[-1])
        bad_order = bool(np.any(times[1:] < times[:-1])) if allow_duplicate_times else bool(np.any(times[1:] <= times[:-1]))
        if (first < lower or (upper is not None and last >= upper)
                or bad_order
                or page["range"] != {"start": str(first), "end": str(last + 1), "unit": "ns", "bounds": "[)"}):
            raise ContractError("conflict", t("Market returned duplicate, unordered or out-of-range observations."))
        frame["time"] = times
    elif page["range"] is not None:
        raise ContractError("conflict", t("Market reported a range without observations."))
    return frame


async def read_window(ctx, series, lower, upper, *, fill="await", source=None, cache_only=False, allow_duplicate_times=None):
    """Read [lower, upper) nanoseconds backwards, retaining the lower bound on every page.

    end selects the oldest page in Market. before selects the newest page and is
    exclusive. The first request fills the whole interval, later pages only read it.
    """
    import pandas as pd

    eff_fill = "none" if cache_only else fill
    identity = series["instrumentId"]
    if allow_duplicate_times is None:
        allow_duplicate_times = (
            series.get("timeframe") is None
            and series.get("capability") in ("liquidations", "trades", "quotes")
        )
    before = upper
    chunks, revision, gaps = [], None, []
    covered_raw: list[tuple[int, int]] = []
    tick_covered_raw: list[tuple[int, int]] = []
    saw_covered = False
    saw_tick_covered = False
    mixed_sources: bool | None = None
    source_segments: list[dict] = []
    while True:
        req = {"instrumentId": identity, "series": series, "start": str(lower), "limit": 10000,
               "fill": "none" if chunks else eff_fill}
        if source:
            req["source"] = source
        if before is not None:
            req["before"] = str(before)
        page = plain(await ctx.call("market.read_series", req))
        if page["instrumentId"] != identity or page["seriesId"] != series["seriesId"]:
            raise ContractError("conflict", t("The Market series identity changed during the read."))
        state = {"revision": page["revision"], "source": page["source"]}
        if revision is not None and state != revision:
            raise ContractError("conflict", t("Market data changed between pages."), {"instrumentId": identity})
        if not chunks:
            gaps = page["gaps"]
            revision = state
        if page.get("coveredSpans") is not None:
            saw_covered = True
            for pair in spans_ns_to_ms(page["coveredSpans"]):
                covered_raw.append((pair[0], pair[1]))
        if page.get("tickCoveredSpans") is not None:
            saw_tick_covered = True
            for pair in spans_ns_to_ms(page["tickCoveredSpans"]):
                tick_covered_raw.append((pair[0], pair[1]))
        if page.get("mixedSources") is not None:
            mixed_sources = bool(mixed_sources or page["mixedSources"])
        if page.get("sourceSegments"):
            source_segments.extend(source_segments_ns_to_ms(page["sourceSegments"]))
        frame = await asyncio.to_thread(_window_page, page, lower, before, allow_duplicate_times=allow_duplicate_times)
        if frame.empty:
            if page["nextBefore"] is not None:
                raise ContractError("conflict", t("Market returned an empty page with a continuation."))
            break
        chunks.append(frame)
        first = int(frame["time"].iat[0])
        if page["nextBefore"] != (str(first) if page["hasMoreBefore"] else None):
            raise ContractError("conflict", t("Market returned an inconsistent series cursor."))
        if first == lower or not page["hasMoreBefore"]:
            break
        if before is not None and first >= before:
            raise ContractError("conflict", t("Market returned a non-advancing series cursor."))
        before = first
    result = await asyncio.to_thread(pd.concat, chunks[::-1], ignore_index=True) if chunks else frame
    meta = {**revision, "seriesId": series["seriesId"], "count": len(result), "gaps": gaps}
    if saw_covered:
        meta["coveredSpans"] = _merge_ms_spans(covered_raw)
    if saw_tick_covered:
        meta["tickCoveredSpans"] = _merge_ms_spans(tick_covered_raw)
    if source_segments:
        distinct_sources = {
            (str(seg.get("sourceId") or ""), str(seg.get("granularity") or ""))
            for seg in source_segments
            if seg.get("sourceId") or seg.get("granularity")
        }
        if len(distinct_sources) > 1:
            mixed_sources = True
        elif mixed_sources is None:
            mixed_sources = False
    if mixed_sources is not None:
        meta["mixedSources"] = mixed_sources
    if source_segments:
        meta["sourceSegments"] = source_segments
    return result, meta


def table_rows(page):
    names = [column["name"] for column in page["columns"]]
    return [dict(zip(names, row, strict=True)) for row in page["rows"]]


async def coverage(ctx, instruments, data):
    sym_ids = [item["instrumentId"] for item in instruments]
    if not sym_ids:
        return []
    rows = []
    for start in range(0, len(sym_ids), COVERAGE_BATCH_SIZE):
        args = {"symbols": sym_ids[start:start + COVERAGE_BATCH_SIZE], "data": data, "limit": 500}
        while True:
            page = plain(await ctx.call("market.read_coverage", args))
            rows.extend(table_rows(page))
            if page["nextCursor"] is None:
                break
            args["cursor"] = page["nextCursor"]
    return rows
