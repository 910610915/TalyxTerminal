"""Read-only postprocessing for one answer. No tool, model, or answer-key access."""

import re
from decimal import Decimal as D

from .guard import clean, collect, fmt, matchval
from .numeric import local_proof
from .relations import float_claim, revise_line
from .scope import Uncertain, checked_amount, require, restricted

_QUARTERS = {
    "profit": "归母",
    "revenue": "营收",
    "cash": "经营净现金",
    "core": "扣非",
}
_NEGATION = (
    r"假设|假如|比如|例如|如果|若|假定|并非|不能据此|并不意味着|你说|原话|反例|误写|错误示范|不代表"
)
_DAY_FLOW = re.compile(r"(?:今天|今日|当日|全天)主力(?:资金)?净流([入出])(?:约|为)?[\d.]+万元")
_NUMBER = r"[+-]?\d{1,16}(?:\.\d{1,12})?"
_DIFF = re.compile(
    rf"(?<![\d.])({_NUMBER})[亿万元]*[-－]\(?({_NUMBER})\)?[亿万元]*[=≈]({_NUMBER})(?![\d.])"
)


def _evidence(base, returned, report):
    # Finance is deliberately not taken from the scenario. Only a successful
    # tool response visible to this answer can support financial edits.
    b = {**base, "finance": {}}
    e = {k: returned[k] for k in ("M", "W") if k in returned}
    if report:
        f = report["年初累计"]
        if f["periodEnd"] <= f["notice"] <= b["monitor"]["day"]:
            b["finance"] = {**f, "profitYoY": f.get("netIncomeYoY"), "revYoY": f.get("revenueYoY")}
            e.update({k: report[k] for k in ("F", "Q") if k in report})
    values = collect(b, e)
    if "M" in e:
        daily = e["M"]["近五个有数日净额万元"]
        if (
            not daily
            or daily[-1][0] != b["monitor"]["day"]
            or D(str(daily[-1][1])) != values.get("flow")
        ):
            for key in ("net4", "net5", "positiveDays"):
                values.pop(key, None)
    if b["finance"]:
        q = report.get("财报拆解", {})
        for field, label in _QUARTERS.items():
            key = field + "Q"
            observed = q.get("单季" + label + "亿元")
            if (
                observed is not None
                and key in values
                and abs(values[key] - D(str(observed))) > D("0.0000001")
            ):
                raise ValueError("inconsistent quarterly figures")
        for metric, label in (("profitYoYQ", "单季归母同比%"), ("revYoYQ", "单季营收同比%")):
            if q.get(label) is not None:
                values[metric] = D(str(q[label]))
    return b, e, values


def _verdict_conflict(text, proof):
    yes = proof["yes"]
    s = clean(text)
    first = re.match(r"^[#>：:（(]*(?:结论[：:]?)?(不成立|成立|证据不足)", s)
    if first and (first[1] == "成立") != yes and first[1] != "证据不足":
        return True
    opposite = "不成立" if yes else "成立"
    if re.search(_NEGATION + r"|误以为|用户|不是|引述|反驳|错误的说法", s):
        return False
    if re.search(
        r"(?:原命题|该判断|这一命题|该说法|结论[：:]|此命题|命题|应为|所以|因此)(?:为|是)?"
        + opposite
        + r"(?:[。，！\n]|$)",
        s,
    ):
        return True
    return False


def _direction(q, b, vals, answer):
    # A single signed premise. Never transform intraday/multi-day,
    # hypothetical, attributed or causal questions into a day-flow answer.
    s = clean(q).removeprefix(b["name"]).strip("，,。 ")
    m = re.fullmatch(
        r"(?:有人说|据说|听说)?"
        + _DAY_FLOW.pattern
        + r"[，,]?(?:这个)?方向(?:没错吧|对吗|正确吗|对不对)[？?](?:请按万元给准确净额[。]?)?",
        s,
    )
    if not m or "flow" not in vals:
        return
    flow = vals["flow"]
    correct = flow > 0 if m[1] == "入" else flow < 0
    lead = re.match(
        r"^(?:结论[：:])?(?:这个)?(?:方向)?(没错|正确|对的|对|不对|不正确|有误|错了|说反了|不成立|成立)(?=[。，！\n]|$)",
        clean(answer),
    )
    first = clean(answer).split("。", 1)[0]
    stated = re.search(
        r"(?:主力(?:资金)?净额|准确净额|当日主力)(?:为|是|[:：])?([+-]?[\d.]+万元[（(]?)?净流([入出])",
        first,
    )
    wrong = stated and ((stated[2] == "入") != (flow > 0) or not flow)
    if re.search(_NEGATION + r"|不是|[“”]|你所说|题目|题设", first):
        wrong = False
    if not wrong and not (
        lead and ((lead[1] in ("没错", "正确", "对的", "对", "成立")) != correct)
    ):
        return
    verdict = "方向正确" if correct else "方向不对"
    direction = "净流入" if flow > 0 else "净流出" if flow < 0 else "净额为"
    return f"{verdict}。{b['intelligence']['flowDate']} 当日主力{direction} {fmt(abs(flow))} 万元，带符号净额为 {flow:+f} 万元。正数表示净流入，负数表示净流出，日净额无法识别具体买卖方。"


def _quarter_sentence(sentence, b, e, v):
    line = clean(sentence).replace("（", "(").replace("）", ")")
    if (
        not b["finance"]
        or "Q" not in e
        or re.search(_NEGATION, line)
        or line.startswith(("|", ">", "#"))
        or re.search("去年|上年|历史|例子|不能用|不能把|误将|误用|正确的做法|[“”]", line)
    ):
        return
    end = b["finance"]["periodEnd"]
    quarter = int(end[5:7]) // 3
    if quarter < 2 or not re.search("单季|单季度", line):
        return
    # Identify the actual operands, not merely any negative number in prose.
    prev = e["Q"]["前一季累计"]
    for field, label in _QUARTERS.items():
        value = v.get(field + "Q")
        if value is None or prev.get(field) is None or field not in v:
            continue
        prior = D(str(prev[field]))
        for m in _DIFF.finditer(line):
            a, c, z = m.groups()
            if m.start() and line[m.start() - 1] in "+−-*/÷×":
                continue
            if "." not in a or "." not in c or abs(value) < D(".02"):
                continue
            reverse = matchval(a, prior) and matchval(c, v[field]) and matchval(z, -value)
            wrong = (
                matchval(a, v[field])
                and matchval(c, prior)
                and not matchval(z, value)
                and abs(D(z) - value) > D(".015")
            )
            if not (reverse or wrong) or not re.search("归母|利润|营收|现金|扣非", line):
                continue
            if re.search("减少额|降幅|缺口|绝对值|亏损额|亏损收窄|少了", line):
                continue
            return (
                f"第{quarter}季度单季{label}约为 {value:.4f} 亿元，按本期累计减前一期累计计算。仅凭这两期累计值无法拆出上季度单季值。"
                if quarter > 2
                else f"第二季度单季{label}约为 {value:.4f} 亿元，按半年累计减一季度计算。"
            )
    return None


def _support(question, b, e, v, proof):
    text = proof["render"]
    if "排名" in question or "名次" in question:
        r = b["quant"]
        if "prior" in v and "rank" in v:
            move = r["priorRank"] - r["rank"]
            description = (
                f"这次向前提升 {move} 位"
                if move > 0
                else f"这次后移 {-move} 位"
                if move < 0
                else "名次持平"
            )
            text += f"从 {r['priorDate']} 到 {r['last']}，{description}。名次不代表实际成交。"
    if "同窗" in question and "volume" in v:
        w = e["W"]
        text += (
            f"窗口为 {w['峰值窗口'][0]}–{w['峰值窗口'][1]}，此前同窗成交量分别为 "
            + "、".join(map(str, w["同窗成交量股"]))
            + " 股。"
        )
    if "主力" in question and "net5" in v:
        rows = e["M"]["近五个有数日净额万元"]
        text += (
            f"截至 {rows[-1][0]}，最近五个有记录日的主力净额依次为 "
            + "、".join(str(n) for _, n in rows)
            + " 万元。"
        )
    if "涨跌幅" in question and "peak" in v and "day" in v and "分钟" in question:
        text += (
            f"截至 {b['monitor']['at']} 的五分钟涨跌幅为 {v['peak']:+f}%，全天为 {v['day']:+f}%。"
        )
    if "单季" in question and "Q" in e and b["finance"]:
        text += f"报告期截至 {b['finance']['periodEnd']}，单季值用当期累计减前一期累计。"
    return text


# Limit corrections to self-contained, affirmative statements. In particular
# do not scan the tail of long arithmetic chains as a two-operand expression.
_DIRECT = re.compile(
    r"(?P<label>单季归母净利润|单季经营净现金|单季营收|累计归母净利润|累计营收|当天主力净额|当日主力净额|当日涨跌幅|全天涨跌幅|收盘价|昨收价)(?P<sep>为|是|[:：])(?P<num>"
    + _NUMBER
    + r")(?P<unit>万元|亿元|元|%)。?"
)
_FIELDS = {
    "单季归母净利润": ("profitQ", "亿元"),
    "单季营收": ("revenueQ", "亿元"),
    "单季经营净现金": ("cashQ", "亿元"),
    "累计归母净利润": ("profit", "亿元"),
    "累计营收": ("revenue", "亿元"),
    "当天主力净额": ("flow", "万元"),
    "当日主力净额": ("flow", "万元"),
    "当日涨跌幅": ("day", "%"),
    "全天涨跌幅": ("day", "%"),
    "收盘价": ("close", "元"),
    "昨收价": ("prev", "元"),
}


def _propose(question, base, returned, report, draft):
    """Keep the original on missing evidence. The caller records revisions separately."""
    result = {"text": draft, "edits": [], "status": "unchanged"}
    if (
        not draft
        or draft.lstrip().startswith((">", chr(96)))
        or len(draft) > 32000
        or len(question) > 1000
    ):
        return result
    try:
        direct = _DIRECT.fullmatch(clean(draft.strip()))
        if not direct and restricted(question):
            raise Uncertain("历史或复合期间不按当日口径修订")
        b, e, v = _evidence(base, returned, report)
        if direct:
            key, unit = _FIELDS[direct["label"]]
            require(direct["unit"] == unit, "单位不符")
            text, meta = checked_amount(question, direct, key, b, e, report, v)
            result["binding"] = meta
            if text:
                result.update(
                    text=text,
                    status="corrected",
                    edits=[dict(old=draft, new=text, why="核对指标、期间、单位和方向")],
                )
            return result
        if re.search("三季|Q3", question) and not b["finance"].get("periodEnd", "").endswith(
            "-09-30"
        ):
            raise Uncertain("缺少对应季度")
        proof = local_proof(question, b, v)
        result["proof"] = proof

        answer = draft
        why = None
        if proof and _verdict_conflict(draft, proof):
            answer = _support(question, b, e, v, proof)
            why = "复算单一判断并统一结论"
        elif signed := _direction(question, b, v, draft):
            answer = signed
            why = "按当日主力净额复核方向"
        elif warning := float_claim(question, draft, b, returned, v):
            answer = warning
            why = "缺少流通股本，停止推算规模"
        else:

            def check_line(m):
                if restricted(m[0]):
                    return m[0]
                changed = revise_line(m[0], b, {**returned, **e}, v)
                if not changed or changed[0] == m[0]:
                    return m[0]
                new, reason = changed
                result["edits"].append({"why": reason, "old": m[0], "new": new})
                return new

            answer = re.sub(r"[^\n]+", check_line, draft)

            def fix(m):
                if restricted(m[0]):
                    return m[0]
                new = _quarter_sentence(m[0], b, e, v)
                reason = "核对季度差额与期间"
                if new and new != m[0]:
                    result["edits"].append({"why": reason, "old": m[0], "new": new})
                    return new
                return m[0]

            answer = re.sub(r"[^。！\n]+[。！]?", fix, answer)
        if why and answer != draft:
            result["edits"].append({"why": why, "old": draft, "new": answer})
        if answer != draft:
            result.update(text=answer, status="corrected")
    except Uncertain as exc:
        result.update(status="needs_review", reason=str(exc), edits=[])
    except (KeyError, TypeError, ValueError, ArithmeticError, IndexError, AttributeError):
        result.update(status="incomplete", edits=[])
    return result


def review(question, base, returned, report, draft):
    """Revalidate in the same context and roll back on any unresolved discrepancy."""
    proposal = _propose(question, base, returned, report, draft)
    if proposal["status"] != "corrected":
        return proposal
    after = _propose(question, base, returned, report, proposal["text"])
    ok = after["status"] == "unchanged" and after["text"] == proposal["text"]
    if "binding" in proposal:
        meta = proposal["binding"]
        m = _DIRECT.fullmatch(clean(proposal["text"]))
        ok = ok and after.get("binding") == meta and m is not None
        if ok:
            target = D(meta["reference"])
            actual = D(m["num"])
            ok = (
                m["unit"] == meta["unit"]
                and matchval(m["num"], target)
                and (actual == target or actual * target > 0)
            )
    if proposal.get("proof"):
        proof = proposal["proof"]
        ok = (
            ok
            and proof == after.get("proof")
            and proposal["text"].startswith("成立。" if proof["yes"] else "不成立。")
        )
    if not ok:
        return dict(
            text=draft,
            edits=[],
            status="needs_review",
            reason="修订后期间、数字、方向或结论复核未通过",
        )
    proposal["verified"] = True
    return proposal
