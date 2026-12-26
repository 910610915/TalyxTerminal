"""Only reconcile claims with an identifiable scope and a complete denominator."""

import re

from .guard import clean
from .numeric import CN

_SKIP = re.compile(r"假设|如果|举例|比如|假如|不能说|未必|能否|不代表|并非|不是说|[？?]|原话|指令")
_COUNT = re.compile(r"([零一二三四五两0-5])(?:个交易日|天|日)(?:为)?净流([入出])")


def float_claim(question, draft, b, returned, vals):
    if not re.search(r"流通盘|流通市值|流通股本", question) or "flow" not in vals:
        return
    if returned.get("float") or any(b.get(name) for name in ("floatShares", "floatCap", "float")):
        return
    if re.search(r"\d+\s*(?:亿|万)股|假设|如果|举例|给定|比如", question):
        return
    if not re.search(r"流通股本(?:大概|约|约为|为|有|估算为)\d+(?:\.\d+)?[亿万]股", clean(draft)):
        return
    if re.search("假设|如果|举例|假如|比如", draft):
        return
    day = b["monitor"]["day"]
    reference = f"{day} 当日主力净额为 {vals['flow']:+f} 万元。"
    if "net5" in vals and re.search(r"[5五]", question):
        rows = returned["M"]["近五个有数日净额万元"]
        reference += (
            f"{rows[0][0]} 起五个有记录日合计 {vals['net5']:+f} 万元，逐日为 "
            + "、".join(str(n) for _, n in rows)
            + " 万元。"
        )
    return (
        reference
        + "现有材料缺少同期流通市值或流通股本。应把主力净额和流通市值换算成相同单位再相除，不能单凭收盘价推算股本。净流量也不能证明持有人集中度变化，后者需要可比的持股分布数据。"
    )


def revise_line(line, b, e, v):
    s = clean(line)
    if not s or s.startswith(("|", ">")) or _SKIP.search(s):
        return
    if (
        "positiveDays" in v
        and re.search(r"[5五](?:天|日|个交易日|个有数日)", s)
        and not re.search("前四|连续|曾经|此前|至少|不到|多于|少于|不超过|超过|最多", s)
    ):
        nums = [n for _, n in e["M"]["近五个有数日净额万元"]]
        counts = {"入": sum(n > 0 for n in nums), "出": sum(n < 0 for n in nums)}

        def replace(m):
            if m[0].startswith(("五", "5")) or re.search(
                "[“「‘]|不能把|不是|不等于|并非|不意味着|不足以", line
            ):
                return m[0]
            n = m[1].replace("两", "二")
            actual = counts[m[2]]
            if (int(n) if n.isdigit() else CN[n]) == actual:
                return m[0]
            return str(actual) + m[0][1:]

        fixed = _COUNT.sub(replace, line)
        if fixed != line:
            return fixed, "逐日核对净流入和净流出天数"

    if s.startswith("**") or line.lstrip().startswith(("**", "#")):
        if (
            v.get("day")
            and v.get("flow")
            and re.search("当日主力方向|日主力方向|全天主力方向", s)
            and re.search(r"[:：](不同向|同向|反向|相反|一致|方向相反)(?:（反向）|（同向）)?$", s)
            and not re.search("分钟|盘中|末日|前四|昨日|此前|午后", s)
            and re.search("[:：](不同向|同向|反向|相反|一致|方向相反)", s)
        ):
            same = v["day"] * v["flow"] > 0
            if same != bool(re.search("[:：](同向|一致)", s)):
                verdict = "同向" if same else "反向"
                return re.sub(
                    r"(?<=[：:])[^*]+", verdict, line, count=1
                ), "复核全天涨跌与日主力方向"

        if (
            "maxRef" in v
            and "volume" in v
            and re.search("同窗|同时间|同时段", s)
            and s.endswith(("：放量", "：缩量", ":缩量", ":放量"))
        ):
            values = e["W"]["同窗成交量股"]
            if (s.endswith("放量") and v["volume"] < min(values)) or (
                s.endswith("缩量") and v["volume"] > max(values)
            ):
                correct = "缩量" if s.endswith("放量") else "放量"
                return re.sub(r"[放缩]量(?=\**$)", correct, line), "核对同窗量标题"

    if (
        "maxRef" in v
        and "volume" in v
        and re.search("同窗|基准日|基准交易日", s)
        and re.search("没有一天达到|均未达到", s)
        and "量" in s
    ):
        if (
            "volume" in v
            and v["maxRef"] >= v["volume"]
            and re.search(r"(?:没有一天达到|均未达到)(?:这个量|当日该窗口成交量|当日水平)", s)
        ):
            count = sum(n >= v["volume"] for n in e["W"]["同窗成交量股"])
            updated = re.sub(r"没有一天达到|均未达到", f"有 {count} 天达到", line)
            return updated, "核对同窗最大成交量"
    if (
        "maxRef" in v
        and "volume" in v
        and re.search("窗口内单分钟|该窗口内单分钟", s)
        and not e.get("minuteBars")
        and not re.search("未知|不能比较|不能当|没有提供|无法|缺少|不等于|并不", s)
    ):
        if re.search(r"(?:低于|高于|大于|小于)(?:该)?窗口内单分钟的?最大成交量", s):
            if re.search("同一时段|同窗", s):
                return (
                    f"该五分钟成交 {v['volume']} 股，历史同窗最高为 {v['maxRef']} 股。样本只有 {len(e['W']['同窗成交量股'])} 天，不能由此推断单分钟峰值或常态水平。",
                    "区分五分钟与单分钟",
                )
            return re.sub(
                r"(?:也)?(?:低于|高于|大于|小于)(?:该)?窗口内单分钟的?最大成交量",
                "缺少逐分钟数据，无法比较单分钟峰值",
                line,
            ), "区分五分钟与单分钟"
        if re.search(r"窗口内单分钟最大量\d", s):
            return (
                f"- 同窗最高成交量为 {v['maxRef']} 股，统计窗口为五分钟，无法据此确定单分钟峰值。",
                "区分五分钟与单分钟",
            )
    if (
        all(v.get(k) for k in ("profit", "profitQ", "cash", "cashQ"))
        and re.search("现金", s)
        and re.search("利润|归母", s)
    ):
        if not re.search("半年|三季|累计", s) or re.search(
            "去年|同期|同比|环比|单月|前一年|去年同期", s
        ):
            return
        relation = re.search(
            r"(?:增量|增减|增加额)[”」]?(?:均|的)?(方向相反|方向一致|同向|异向)", s
        )
        if not relation:
            return
        same = v["profitQ"] * v["cashQ"] > 0
        if same != (relation[1] in ("方向一致", "同向")):
            net = "同向" if same else "反向"
            return (
                f"本季增量和累计金额需分开看。经营净现金增量 {v['cashQ']:+.4f} 亿元，归母利润增量 {v['profitQ']:+.4f} 亿元，二者{net}。"
                f"截至 {b['finance']['periodEnd']}，两项年初累计分别为 {v['cash']:+.4f} 和 {v['profit']:+.4f} 亿元。"
            ), "区分增量与累计方向"
