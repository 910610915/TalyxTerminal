"""Final consistency checks. Use cumulative differences, never infer YoY growth from their sign."""

import re
from decimal import Decimal as D

from .candidate import research as base


def check(text, finance, h1):
    if not h1 or not finance:
        return text
    try:
        a, b = (D(str(finance[k])) - D(str(h1[k])) for k in ("cash", "profit"))
        if not (a.is_finite() and b.is_finite()) or not a or not b:
            return text
    except (KeyError, TypeError, ArithmeticError):
        return text

    def render(n):
        return format(n, "+f").rstrip("0").rstrip(".") if "." in format(n, "f") else format(n, "+f")

    pieces = re.split("(?<=[。！？])", text)
    for i, s in enumerate(pieces):
        if not re.match(
            r"(?:两者|二者|这两项|两项|二者的|两者的)(?:变化)?(?:方向相反|方向相同|同向|方向一致|方向不一致)",
            s,
        ):
            continue
        ctx = "".join(pieces[max(0, i - 2) : i])
        if not all(
            re.search(x, ctx)
            for x in ["半年|上半年|中报", "前三季|三季报", "经营.*现金", "归母|净利"]
        ):
            continue
        if re.search("同比|环比|去年|增速|扣非|股价|市盈率|净流入资金|主力|预计|假设", ctx + s):
            continue
        if not all(
            re.search(r"(?<![\d.])" + re.escape(render(abs(x))[1:]) + r"(?:0+)?(?![\d.])", ctx)
            for x in (a, b)
        ):
            continue
        same = a * b > 0
        if same != bool(re.search("方向相反|方向不一致", s)):
            continue
        pieces[i] = (
            f"从半年报到三季报，经营现金流净额与归母净利润的累计值分别变化 {render(a)} 亿、{render(b)} 亿元，增量"
            + ("同号" if same else "异号")
            + "。这只反映单季金额的正负，不能说明同比趋势。"
        )
    return "".join(pieces)


async def research(q, symbol, day, b, available, fetch, ask, header="", load=None):
    got = {}

    def take(k):
        got[k] = fetch(k)
        return got[k]

    z = await base(q, symbol, day, b, available, take, ask, header, load)
    if "Q" in z.get("facts", {}) and b["finance"].get("periodEnd", "").endswith("-09-30"):
        x = check(z["text"], b.get("finance"), got.get("Q", {}).get("前一季累计"))
        if x != z["text"]:
            z.update(original=z["text"], text=x)
    return z
