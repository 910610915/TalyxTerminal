"""Use the same Sina classification for the industry ranking and the drill-down."""
import json
import math
import re

SOURCE = "新浪行业行情"
ROOT = "https://vip.stock.finance.sina.com.cn"


async def catalog(egress):
    raw = await egress.bytes(SOURCE, ROOT + "/q/view/newSinaHy.php", timeout=8)
    payload = json.loads(raw.decode("gb18030").partition("=")[2].strip().rstrip(";"))
    return [row for key, line in payload.items() if re.fullmatch(r"new_[a-z0-9_]+", key)
            and isinstance(line, str) and len(row := line.split(",")) >= 6 and row[0] == key]


async def members(egress, name):
    # Never pass user input as a vendor node. Names belong to this catalog only.
    matches = [row for row in await catalog(egress) if row[1] == name]
    if len(matches) != 1:
        return []
    node, _, count = matches[0][:3]
    result = {}
    for page in range(1, min(10, (int(count) + 79) // 80) + 1):
        rows = await egress.json(
            SOURCE, ROOT + "/quotes_service/api/json_v2.php/Market_Center.getHQNodeData",
            params={"node": node, "page": page, "num": 80, "sort": "changepercent", "asc": 0,
                    "symbol": "", "_s_r_a": "page"}, timeout=8,
        )
        if not isinstance(rows, list):
            raise ValueError("Invalid Sina industry response")
        before = len(result)
        for r in rows:
            symbol = str(r.get("symbol", "")).lower()
            if not re.fullmatch(r"(sh|sz|bj)[0-9]{6}", symbol) or not r.get("name"):
                continue
            code = symbol[2:] + "." + symbol[:2].upper()
            try:
                pct = float(r["changepercent"])
            except (TypeError, ValueError, KeyError):
                pct = None
            result[code] = dict(code=code, name=r["name"], pct=pct if pct is not None and math.isfinite(pct) else None)
        if len(rows) < 80 or len(result) == before:
            break
    return list(result.values())
