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
