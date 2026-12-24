"""Market research columns at an explicit knowledge cutoff, in Quant's frozen-input shapes."""
from __future__ import annotations

import asyncio

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from . import market_inputs as M
from .materials import plain

REVISION_BATCH = 25  # names per batch so coverage items stay well inside one page


async def read_pages(ctx, request, *, cache_only: bool = False):
    """Read one fixed query. Market repeats its whole-query unmapped count on every page."""
    if "asOf" not in request:
        raise ValueError(t("Research reads need an explicit asOf cutoff"))
    eff_fill = "none" if cache_only else request.get("fill")
    rows, coverage = [], []
    batches = [request]
    if "symbols" in request:
        names = request["symbols"]
        batches = [{**request, "symbols": names[i:i + REVISION_BATCH]} for i in range(0, len(names), REVISION_BATCH)]
    unmapped = 0
    note = None
    for batch in batches:
        cursor = state = None
        start = len(rows)
        while True:
            args = {**batch, "limit": 5000}
            if eff_fill is not None:
                args["fill"] = eff_fill
            if cursor is not None:
                args.update(cursor=cursor, fill="none")
            page = plain(await ctx.call("market.read_research", args))
            meta = [(row["instrumentId"], row["revision"], row.get("identityRevision"), row.get("source"))
                    for row in page["meta"]]
            signature = (meta, page["unmapped"], page["total"], page["columns"])
            if state is not None and signature != state:
                raise ContractError("conflict", t("Market research changed between pages."))
            if state is None:
                coverage.extend(page["meta"])
                unmapped += page["unmapped"]
                note = page["note"] or note
                state = signature
            records = await asyncio.to_thread(M.table_rows, page)
            if "symbols" in batch and any(r["instrumentId"] not in batch["symbols"] for r in records):
                raise ContractError("conflict", t("Market returned research for another instrument."))
            rows.extend(records)
            cursor = page["nextCursor"]
            count = len(rows) - start
            if cursor is None and count == page["total"]:
                break
            if cursor != str(count) or not records or count >= page["total"]:
                raise ContractError("conflict", t("Market returned an incomplete research table."))
    return {"rows": rows, "coverage": coverage, "unmapped": unmapped, "note": note}
