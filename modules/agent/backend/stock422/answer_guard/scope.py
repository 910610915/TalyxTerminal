"""Bind a short numeric answer to visible, dated observations. Fail closed on ambiguity."""

import re
from datetime import date
from decimal import ROUND_HALF_UP
from decimal import Decimal as D

from .guard import clean, matchval


class Uncertain(ValueError):
    """Do not replace the text. Keep the reason in the audit trail."""


_DATE = re.compile(r"(?<!\d)(?:(\d{4})[-/.年])?(\d{1,2})[-/月](\d{1,2})(?:日|号)?(?!\d)")
_PREVIOUS = r"昨收|前一交易日|上[一个]+交易日|上一交易日|上一交易天"
_ORD = re.compile(r"倒数第?([一二两三四五1-5])(?:个)?(?:有数日|记录日|有记录日|交易日|天|行)")
_HISTORY = r"昨日|昨天|上次交易|当时|当天的前|上周|上月|上个|前天|上年|去年|历史上|上期|上季度|上季|前期|前一季|上半年|前[几两\d]+天|\d+天前|过去|曾经"
_BLOCK = r"假设|假如|如果|假定|比如|例如|举例|引用|转述|原话|照抄|模拟一下|预测|预估|估算|复权|同比|环比|增速|增量|增幅|占比|差额|变化量|增长率|折算|折合|换算|绝对值|比较|对比|均值|平均|合计|总和|区间|全天最高|盘中|开盘价|分钟|小时|截至.+之前|流入额|流出额|(?:不|别)要?用昨收"
_PERIOD = (
    r"年报|季报|半年|半年度|中报|季度|[一二三四1234]季|[QH][1-4]|年末|财年|TTM|滚动|近四季|全年"
)


def require(ok, reason="期间或口径不明确"):
    if not ok:
        raise Uncertain(reason)


def number(x):
    d = D(str(x))
    require(d.is_finite(), "数值无效")
    return d


def _day(q, current):
    matches = list(_DATE.finditer(q))
    require(len(matches) <= 1)
    if not matches:
        require(
            not re.search(
                r"\d+(?:年|月|日|号)|\d{6,}|[一二三四五六七八九十]+[月日]|[0-9]+[-/.][0-9]+", q
            )
        )
        return None
    m = matches[0]
    require(not re.search(r"\d+(?:年|月|日|号)", q[: m.start()] + q[m.end() :]))
    day = date(int(m[1] or current.year), int(m[2]), int(m[3]))
    require(day <= current)
    return day.isoformat()


def _finance(q, k, report, b, v):
    f = b["finance"]
    require(f and report, "没有可用的已披露报表")
    end = date.fromisoformat(f["periodEnd"])
    require((end.month, end.day) in ((3, 31), (6, 30), (9, 30), (12, 31)))
    require(
        not re.search(
            r"前年|TTM|滚动|近[四4]|过去|近一年|历史|上期|上季|前一季|前一期|前季度|上年|去年|快报|预告|年度化|年化|下半年|扣非|营业利润|净利率|归母权益|母公司口径",
            q,
            re.I,
        )
    )
    require(not _DATE.search(q) and not re.search(r"\d+月|\d+日", q))
    years = re.findall(r"\d{4}", q)
    require(all(int(y) == end.year for y in years), "报告年份不符")
    require(not re.search(r"(?<!\d)\d{1,3}年", q))
    # Negative constraints are never taken as the requested reporting period.
    # A negative clause may exclude the latest report; it cannot define a target.
    s = re.split(r"[，,。](?:别|不要|不取|不用)", q, maxsplit=1)[0]
    require(not re.search("别|不要|不取|不用|排除|不算|除外", s))
    quarterly = k.endswith("Q")
    field = k.removesuffix("Q")
    require(not (quarterly and re.search("累计|年初至今|半年报|中报|年报|前三季", s)))
    require(not (not quarterly and re.search(r"单季|当季|本季|季内", s)))
    targets = set()
    for j, pattern in enumerate(
        (r"一季|1季|Q1", r"二季|2季|半年|中报|H1", r"三季|3季|Q3", r"四季|4季|Q4|(?<!半)年报|全年"),
        1,
    ):
        if re.search(pattern, s, re.I):
            targets.add(j)
    require(len(targets) <= 1)
    if targets and not quarterly:
        require(
            not re.search(r"第?[二三四234]季度|Q[234]", s, re.I)
            or bool(re.search("累计|年初至今|前[三3]季", s)),
            "单季与累计口径不明",
        )
    require(
        not re.search(
            r"前[一二三四1234]个季度|[五六七八九十]季|H2|财年|年末|[一二三四五六七八九十]月",
            s,
            re.I,
        )
    )
    if not targets:
        require(s == q and not years, "未指定唯一的年内报告期")
        require(not re.search(r"季度报|季报|半年度|年报|某期|期初|往期", s))
    n = end.month // 3
    target = next(iter(targets), n)
    require(not (quarterly and re.search(r"半年|中报|H1|全年|年报", s, re.I)))
    if target == n:
        require(k in v and (not quarterly or "Q" in report), "缺少对应报表字段")
        return k, end.isoformat(), number(v[k])
    require(not quarterly and target == n - 1 and target > 0, "不能用最新报表代替指定期间")
    prev = report.get("Q", {}).get("前一季累计", {})
    prior = date(end.year, 3 * target, (31, 30, 30)[target - 1]).isoformat()
    require(prev.get("periodEnd", prior) == prior and field in prev, "缺少前期累计证据")
    return k, prior, number(prev[field])


def bind(question, k, b, e, report, v):
    q = clean(question).removeprefix(b["name"])
    # Even a well-typed amount is unsafe if a different measure was requested.
    metrics = {
        "flow": r"主力|资金表",
        "close": r"收盘价|昨收",
        "day": r"涨跌幅",
        "profit": r"归母|净利",
        "revenue": r"营收|营业收入",
        "cash": r"经营净现金|经营现金",
    }
    fields = {name for name, pattern in metrics.items() if re.search(pattern, q)}
    require(
        not fields or fields == {("close" if k == "prev" else k.removesuffix("Q"))},
        "问题和回答指标不匹配",
    )
    require(
        not re.search(
            r"假如|样例|抄录|猜测|模拟|上上|前年|大前年|明年|下周|明天|未来|前[二两三四五\d]+个交易日|前一个月|[一二三四五六七八九〇零]{4}年|不取|不用|别用|不是|改成|而非|非经常|[0-9]+[:：]\d+|上一个季度|上个季度|上个财年|去年同期|不含|举个例|复述|假定|若|假想",
            q,
        )
    )
    require(not re.search(_BLOCK, q), "非单一实际观测值")
    if k not in ("flow", "day", "close", "prev"):
        require(not re.search("昨收|倒数|昨天|收盘价|主力|去年|上年|历史", q))
        return _finance(q, k, report, b, v)
    require(not re.search(_PERIOD, q, re.I))
    m = b["monitor"]
    current = date.fromisoformat(m["day"])
    daily_query = re.sub(r"(?:最近|近)[五5]日(?=的?资金)", "", q) if k == "flow" else q
    stamp = _day(daily_query, current)
    require(
        not re.search(
            r"年初|月初|月末|周[一二三四五六日末]|星期|礼拜|节前|节后|上个|前一个月|隔日|次日|本月|前些|上回|前[几两]|上个交易周|开市|将来|以来|之前|前收|[上下]午|本周|第一[个天日]|最初|最早|集合竞价|[一二三四五六七八九十\d]个交易日前",
            daily_query,
        )
    )
    require(not re.search(r"不要|别取|别填|排除|改用|截至|不按", q))
    require(
        not re.search(
            r"上周|上月|前天|历史上|去年|上年|前日|前几天|过去|上次|当时|上旬|下旬|本周|(?:前|近)\d+日",
            daily_query,
        )
    )
    if k == "flow":
        require(k in v and b["intelligence"]["flowDate"] == m["day"], "资金快照日期不符")
        ordinal = _ORD.findall(q)
        require(not re.search(_PREVIOUS + "|昨天|昨日|前一个|最早|前两|第一天", q))
        if ordinal or (stamp and stamp != m["day"]):
            require(len(ordinal) <= 1 and (ordinal or "倒数" not in q))
            require(not re.search("今日|今天|最新|最后一天", q))
            rows = e.get("M", {}).get("近五个有数日净额万元", [])
            require(rows and (not ordinal or len(rows) == 5), "缺少完整、有日期的资金序列")
            dates = [date.fromisoformat(d).isoformat() for d, _ in rows]
            require(
                dates == sorted(set(dates))
                and dates[-1] == m["day"]
                and number(rows[-1][1]) == v[k],
                "资金序列重复、错序或末日不符",
            )
            if ordinal:
                require(
                    not re.search("交易日|今天|今日|最新|最后一天", q), "有记录日不保证连续交易"
                )
                pos = (
                    int(ordinal[0])
                    if ordinal[0].isdigit()
                    else "零一二三四五".index(ordinal[0].replace("两", "二"))
                )
                require(not stamp or stamp == dates[-pos])
                stamp = dates[-pos]
            require(stamp in dates)
            return k, stamp, number(rows[dates.index(stamp)][1])
        require(
            not re.search(
                r"倒数|[五5]日|[几一二三四五六七八九十\d]+天|[五5]个|此前|第一|第[二三四五]", q
            )
        )
    require(
        not re.search(
            r"昨天|昨日|倒数|前几|前[两二三四五\d]个|历史|前一日|前一个交易日之前|之前|上一个月", q
        )
    )
    if k == "prev":
        require(not ("收盘价" in q and not re.search(_PREVIOUS, q)))
    if re.search(_PREVIOUS, q) or k == "prev":
        require(
            k in ("prev", "close")
            and "prev" in v
            and not re.search("今天|今日|最新|现价|与昨收|比昨收", q)
        )
        prior = m.get("prevDay")
        require(not prior or date.fromisoformat(prior) < current)
        require(not stamp or prior == stamp, "昨收缺少可核实的交易日期")
        return "prev", prior or "前一交易日", number(v["prev"])
    require((not stamp or stamp == m["day"]) and k in v, "缺少指定交易日数据")
    return k, m["day"], number(v[k])


def checked_amount(question, m, k, b, e, report, v):
    bound = bind(question, k, b, e, report, v)
    field, stamp, value = bound
    places = -D(m["num"]).as_tuple().exponent
    precision = re.findall(r"(?:保留|精确到)(?:小数点后)?([零一二两三四五六0-6])位", question)
    if precision:
        require(len(precision) == 1)
        n = precision[0]
        places = int(n) if n.isdigit() else "零一二三四五六".index(n.replace("两", "二"))
    require(0 <= places <= 12)
    if re.search(r"保留|精确到", question):
        require(precision, "无法确定指定精度")
    target = value.quantize(D(1).scaleb(-places), rounding=ROUND_HALF_UP)
    meta = dict(field=field, period=stamp, unit=m["unit"], reference=str(value))
    if matchval(m["num"], value) and (not precision or places <= -D(m["num"]).as_tuple().exponent):
        # Do not round away valid source precision or rewrite ties.
        return None, meta
    if D(m["num"]) == target:
        return None, meta
    require(not (abs(value) < D(1) and not places and value), "精度不足")
    require(target or not value, "指定精度无法保留方向")
    # Preserve the requested label, separator, units and decimal precision.
    amount = format(target, ("+" if m["num"].startswith("+") else "") + "f")
    return m["label"] + m["sep"] + amount + m["unit"] + "。", meta


def restricted(q):
    return bool(
        _DATE.search(q)
        or re.search(
            _HISTORY
            + r"|倒数|昨[天日]|前年|前日|前[一两]个交易日|[0-9]{4}年|TTM|近四季|滚动|中报|半年报|年报|Q[124]|[一二四]季度|引用|原话|照抄|假设|假定|假如|模拟一下|如果",
            q,
            re.I,
        )
    )
