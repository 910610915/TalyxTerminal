"""Output guard. No question bank, answer key, file access or new evidence tools."""

import re
from decimal import Decimal as D

from modules.agent.backend.stock422 import engine
from modules.agent.backend.stock422.intent import FIELDS

BAD = (ValueError, LookupError, ArithmeticError, TypeError)


def fmt(v):
    if not isinstance(v, D):
        return str(v)
    s = format(v, "f")
    return s.rstrip("0").rstrip(".") if "." in s else s


def collect(b, e):
    vals = {}
    for k in FIELDS:
        if k in ("unknown", "seen", "lastWin", "lossMax"):
            continue
        try:
            vals[k] = engine.measure(k, b, e, "")
        except BAD:
            pass
    f = b["finance"]
    if "profit" in vals:
        for k in ("revYoY", "profitYoY", "roe"):
            try:
                vals[k] = engine.number(f[k])
            except BAD:
                pass
        if "Q" in e and "revenue" in vals:
            try:
                vals["revenueQ"] = vals["revenue"] - engine.number(e["Q"]["前一季累计"]["revenue"])
            except BAD:
                pass
    if "profit" in vals and "core" in vals:
        vals["gap"] = vals["profit"] - vals["core"]
    if vals.get("avgRef", 0) > 0 and "volume" in vals:
        vals["volX"] = vals["volume"] / vals["avgRef"]
    return vals


LABELS = {
    **FIELDS,
    "revenueQ": "单季营收亿元",
    "gap": "累计归母减扣非亿元",
    "volX": "成交量为同窗均量的倍数",
    "revYoY": "累计营收同比%",
    "profitYoY": "累计归母同比%",
    "roe": "累计ROE%",
}


def clean(s):
    return re.sub(
        r"(?<=\d),(?=\d{3}(?!\d))|[ *\x60_\t]",
        "",
        s.replace("−", "-").replace("－", "-").replace("％", "%"),
    )


def matchval(n, v):
    return abs(D(n) - v) <= D("0.5") * D(10) ** D(n).as_tuple().exponent


def predicate(q):
    return bool(
        re.search(
            "只判断|只核对|只验|是否成立|真还是假|是否为真|说法对吗|判断正误|验证.{0,12}说法", q
        )
    ) and not re.search("为什么|原因|归因|如何|建议|怎么办|能否买", q)
