"""Small, stable projections for AI readers. Leave the workspace feed unchanged."""

from hashlib import blake2s

from talyx_sdk import ContractError, wire

from .public_results import IntelligencePageResult, IntelligencePageRow


async def read_page(service, query):
    data = await service.read(query.symbol, query.asOf, stock_feed=query.kind)
    sections = data["sections"]
    if data["symbol"] != query.symbol or len(sections) != 1 or sections[0]["kind"] != query.kind:
        raise ContractError("invalid_input", "股票或栏目不匹配")
    sec = sections[0]
    rows = [
        IntelligencePageRow.model_validate(
            {k: r.get(k) for k in IntelligencePageRow.model_fields}
        ).model_dump()
        for r in sec["rows"]
        if r.get("symbol") in (None, query.symbol) and r.get("at")
    ]
    rows.sort(key=lambda r: r["at"], reverse=True)
    digest = blake2s(
        wire.encode([query.symbol, query.kind, query.asOf, rows]), digest_size=16
    ).hexdigest()
    start = 0
    if query.cursor:
        offset, old = query.cursor.split("-")
        start = int(offset)
        if old != digest or not 0 < start < len(rows):
            raise ContractError("invalid_input", "快照已更新或游标不匹配，请从第一页重新读取")
    end = min(start + query.limit, len(rows))
    while True:
        page = IntelligencePageResult(
            symbol=query.symbol,
            kind=query.kind,
            asOf=query.asOf,
            source=sec["source"],
            note=sec.get("note"),
            asAt=sec.get("asAt"),
            total=len(rows),
            rows=rows[start:end],
            nextCursor=f"{end}-{digest}" if end < len(rows) else None,
        ).model_dump()
        # Keep whole records. Reserve space below the 20,000-character AI limit.
        if len(wire.encode(page).decode("utf8")) <= 18500:
            return page
        if end <= start + 1:
            raise ContractError("too_large", "单条记录过大，请在信息差查看原文")
        end -= 1
