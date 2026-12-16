"""Capture the Market archive once for each run without live requests in the simulation."""
import json
import os
import re
from tempfile import NamedTemporaryFile

from .materials import plain


async def freeze(ctx, directory, symbols):
    names = sorted({s for s in symbols if s and re.fullmatch(r"\d{6}\.(SH|SZ|BJ)", s)})
    if not names:
        return None
    path = directory / "intelligence.jsonl"
    if path.exists():
        return str(path)
    cursor, through = 0, None
    with NamedTemporaryFile(dir=directory, mode="w", encoding="utf-8", delete=False) as stream:
        temporary = stream.name
    try:
        with open(temporary, "w", encoding="utf-8") as stream:
            while True:
                page = plain(await ctx.call("market.read_intelligence_archive",
                                            {"symbols": names, "cursor": cursor, "through": through}))
                for row in page["rows"]:
                    stream.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
                through, cursor = page["through"], page["nextCursor"]
                if cursor is None:
                    break
        # Concurrent sweep windows share one immutable capture.
        try:
            os.link(temporary, path)
        except FileExistsError:
            pass
    finally:
        os.unlink(temporary)
    return str(path)


async def snapshot(ctx, instruments):
    """Versioned Market evidence captured once per strategy freeze; never call Market in a replay."""
    import asyncio
    import logging

    symbols = sorted({str(inst.get("symbol") or inst["column"]).removeprefix("CN:")
                      for inst in instruments})
    symbols = [s for s in symbols if re.fullmatch(r"\d{6}\.(SH|SZ|BJ)", s)]
    if not symbols:
        return None
    by_symbol = {}
    cursor, through = 0, None
    try:
        async with asyncio.timeout(12):
            while True:
                page = plain(await ctx.call("market.read_intelligence_archive", {
                    "symbols": symbols, "cursor": cursor, "through": through}))
                if through is not None and through != page["through"]:
                    raise ValueError("Archive watermark changed")
                through = page["through"]
                for row in page["rows"]:
                    if row["symbol"] in symbols and type(row["availableAt"]) is int:
                        by_symbol.setdefault(row["symbol"], []).append(row)
                if page["nextCursor"] is None:
                    break
                if page["nextCursor"] <= cursor:
                    raise ValueError("Invalid archive cursor")
                cursor = page["nextCursor"]
    except Exception:
        logging.getLogger(__name__).warning("Optional Market intelligence unavailable", exc_info=True)
        return None
    for records in by_symbol.values():
        records.sort(key=lambda record: record["availableAt"])
    return {"through": through, "records": by_symbol}
