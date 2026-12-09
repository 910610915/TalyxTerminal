"""Tencent A-share industry/concept rankings and their provider-specific member lists."""

from __future__ import annotations

import re

from talyx_sdk.i18n import t

from ..common import MarketError
from .common import _opt_float, is_non_theme_concept


BOARD_URL = "https://proxy.finance.qq.com/cgi/cgi-bin/rank/pt/getRank"
MEMBERS_URL = "https://proxy.finance.qq.com/cgi/cgi-bin/rank/hs/getBoardRankList"


async def rank_rows(egress, url, selector):
    rows = {}
    offset = 0
    while True:
        payload = await egress.json("tencent", url, params={
            **selector, "direct": "down", "sort_type": "price", "offset": offset, "count": 200,
        }, timeout=6.0)
        data = payload.get("data") if isinstance(payload, dict) and payload.get("code") == 0 else None
        page = data.get("rank_list") if isinstance(data, dict) else None
        total = data.get("total") if isinstance(data, dict) else None
        if not isinstance(total, int) or not isinstance(page, list) or not page:
            raise MarketError("source_unavailable", t("No data"), source_id="tencent")
        for item in page:
            if isinstance(item, dict) and item.get("code"):
                rows[item["code"]] = item
        offset += len(page)
        if offset >= total:
            return rows.values()


def _symbol(code):
    match = re.fullmatch(r"(sh|sz|bj)([0-9]{6})", str(code))
    return f"{match[2]}.{match[1].upper()}" if match else None


def _scale(value, factor):
    number = _opt_float(value)
    return number * factor if number is not None else None


def board_rows(items, kind):
    boards = []
    for item in items:
        code, name = item["code"], item.get("name")
        pct = _opt_float(item.get("zdf"))
        if not re.fullmatch(r"pt[0-9]+", code) or not name or pct is None:
            continue
        if kind == "concept" and is_non_theme_concept(name):
            continue
        breadth = re.fullmatch(r"(\d+)/(\d+)", str(item.get("zgb")))
        leader = item.get("lzg") or {}
        symbol = _symbol(leader.get("code"))
        boards.append({
            "code": code, "name": name, "kind": kind, "pct": pct,
            "last": _opt_float(item.get("zxj")), "turnover": _scale(item.get("turnover"), 10_000),
            "up": int(breadth[1]) if breadth else None, "total": int(breadth[2]) if breadth else None,
            "down": None, "leader": {"name": leader.get("name"), "code": symbol,
                                     "pct": _opt_float(leader.get("zdf"))} if symbol and leader.get("name") else None,
        })
    return sorted(boards, key=lambda row: -row["pct"])


def member_rows(items, identity, industry):
    rows = []
    for item in items:
        code = _symbol(item["code"])
        if not code or not item.get("name"):
            continue
        rows.append({
            "code": code, "symbol": code, "name": item["name"], "market": "CN", "venue": "CN", "ccy": "CNY",
            "dp": 2, "instrumentId": identity.find_code("CN", code), "industry": industry,
            "pct": _opt_float(item.get("zdf")), "last": _opt_float(item.get("zxj")),
            "turnover": _scale(item.get("turnover"), 10_000), "cap": _scale(item.get("zsz"), 100_000_000),
            "turnPct": _opt_float(item.get("hsl")), "volRatio": _opt_float(item.get("lb")),
            "pe": _opt_float(item.get("pe_ttm")), "pb": _opt_float(item.get("pn")),
            "floatCap": _scale(item.get("ltsz"), 100_000_000), "sym": False, "crypto": False,
        })
    return sorted(rows, key=lambda row: row["pct"] if row["pct"] is not None else float("-inf"), reverse=True)
