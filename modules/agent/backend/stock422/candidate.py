"""Use latest utterance for pure quantity arithmetic."""

import re
from decimal import Decimal

from .agent422 import research as frozen
from .intent import FIELDS


def shares(q):
    sentence = q.split("用户补充，以这句为准：")[-1]
    if not re.search("差额|相差|差几|还差|少几|还差多少|差多少|多了多少", sentence):
        return
    if re.search(
        "每股|[元手%]|费用|金额|市值|万股|亿股|假设|分别|如果|不含|不是|并非|另|除外|以外|计划卖|下单买",
        sentence,
    ):
        return
    # One explicitly labelled current and target pair; do not consume dates or stock codes.
    pattern = r"([0-9]{1,12})\s*股"
    if len(re.findall(pattern, sentence)) != 2:
        return
    current = re.search(
        r"(?:现有|现在|目前|当前|持有|手上|手里)(?:持有|有|持仓|是|为)?\s*" + pattern, sentence
    )
    goal = re.search(
        r"(?:目标|希望|想要|调到|增至|减至)(?:持有|持仓|是|为)?\s*" + pattern, sentence
    )
    if not current or not goal or current.end() == goal.end():
        return
    a, b = int(current[1]), int(goal[1])
    delta = b - a
    return (
        f"目标 {b} 股减当前 {a} 股，"
        + (
            f"还差 {delta} 股。"
            if delta > 0
            else f"当前比目标多 {-delta} 股。"
            if delta < 0
            else "差额为 0 股。"
        )
        + "仅计算差额，未执行交易。"
    )


def explain(out):
    z = out["proof"]
    v = z["values"]

    def num(s):
        return format(Decimal(v[s]), ".5f").rstrip("0").rstrip(".")

    def token(m):
        k = m[0]
        if k in FIELDS:
            return FIELDS[k] + ("(" + num(k) + ")" if k in v else "")
        return {"abs": "绝对值", "same": "同号", "opposite": "异号"}.get(k, k)

    lines = []
    for t, ok in zip(z["tests"], z["flags"]):
        rendered = re.sub(r"\b[a-zA-Z]\w*\b", token, t)
        lines.append(
            rendered
            + "，"
            + {True: "符合", False: "不符合", None: "其他条件已足以判定，本项未核实"}[ok]
        )
    title = "成立" if z["verdict"] == "成立" else "不成立"
    rule = {"all": "需全部成立", "any": "任一即可"}.get(
        z["rule"],
        z["rule"].replace(">=", "至少").replace("<=", "至多").replace("==", "恰好") + "项成立",
    )
    return (
        title
        + "。"
        + (rule + "，已满足" + str(z["flags"].count(True)) + "项。" if len(lines) > 1 else "")
        + "。".join(lines)
        + "。"
    )


async def research(q, symbol, day, b, available, fetch, ask, header="", load=None):
    if symbol == b.get("symbol") and day == b.get("monitor", {}).get("day"):
        text = shares(q)
        if text:
            return dict(text=text, mode="本地差额", reads={}, plan={})
    evidence = {}

    def get(k):
        x = fetch(k)
        evidence[k] = x
        return x

    async def wrap(role, inst, msg):
        if role in ("draft", "review", "final"):
            msg = dict(msg)
            # Only pass the validated sources actually available at the current step.
            confirmed = msg["核对事实"]
            if "Q" in confirmed:
                msg["上期累计原数_亿元"] = evidence["Q"]["前一季累计"]
            if "F" in confirmed:
                msg["报告期扣非归母原数_亿元"] = evidence["F"]["扣非归母亿元"]
            if "M" in confirmed:
                rows = evidence["M"]["近五个有数日净额万元"]
                biggest = max(rows, key=lambda x: abs(x[1]))
                total = sum(Decimal(str(t)) for _, t in rows)
                msg["金额核对"] = {
                    "五日绝对净额最大的一天": biggest,
                    "同口径合计": str(total),
                    "剔除最大绝对值日后合计": str(total - Decimal(str(biggest[1]))),
                }
            inst += """
必须区分已给原数、可复算的增量、未知原因。原始依据、核对事实和附表同等可用，不得把已给字段写成缺失。检查证据能否解释某个反常点，不证明则说明哪种解释仍可能、补哪一项可以区分。不要把样本内排名说成已过期或实盘，也不能用现金流代替回款。优先原问，不要重复限制。"""
            if role == "final":
                inst += """
以原问题为中心，首句先给读者最有用的发现。用同口径的具体反例或对照说明为什么，不推测未观测事实。limits 用一句话写能验证关键假说的下一条可查证据，避免泛泛说多观察。去掉与用户目标无关的数字。"""
            role = "plus_" + role
        return await ask(role, inst, msg)

    out = await frozen(q, symbol, day, b, available, get, wrap, header, load)
    if out.get("proof"):
        out["text"] = explain(out)
    return out
