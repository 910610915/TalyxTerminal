"""Conservative local predicates for closed assertions. Does not select skills or request data."""

import operator
import re

from modules.agent.backend.stock422.engine import UNITS

from .guard import LABELS, D, clean, fmt, predicate

CN = dict(zip("零一二三四五六七八九十", range(11)))
ops = {
    "大于": ">",
    "高于": ">",
    "超过": ">",
    "多于": ">",
    "小于": "<",
    "低于": "<",
    "少于": "<",
    "不小于": ">=",
    "至少": ">=",
    "不少于": ">=",
    "不高于": "<=",
    "不超过": "<=",
    "至多": "<=",
    "等于": "==",
    "不低于": ">=",
    "多过": ">",
}
compare = {
    ">": operator.gt,
    "<": operator.lt,
    ">=": operator.ge,
    "<=": operator.le,
    "==": operator.eq,
}
rx = "|".join(sorted(ops, key=len, reverse=True))


def atom(s):
    s = re.sub(r"^(?:本日|收盘后|最近一次的|是否|本次)", "", s.strip("，。？：: ")).replace(
        "的", ""
    )
    ab = "绝对值" in s or "绝对涨跌幅" in s
    s = s.replace("绝对值", "").replace("绝对涨跌幅", "涨跌幅")
    options = [
        ("day", r"(?:全天|当日|日|今天)?涨跌幅"),
        ("peak", r"(?:最强|最猛|峰值)(?:5|五)分钟涨跌幅"),
        ("volume", r"(?:最强|最猛|峰值)(?:5|五)分钟成交(?:量|股数)"),
        (
            "maxRef",
            r"(?:此前|历史)?(?:各基准日)?(?:同窗|同时间段|同时段)(?:最大|最高)成交(?:量|股数)",
        ),
        ("avgRef", r"(?:此前|历史)?(?:各基准日)?(?:同窗|同时间段|同时段)(?:平均成交量|均量)"),
        ("rank", r"(?:最近一次|最新|本期|这次)(?:动量)?(?:排名|名次)"),
        ("prior", r"(?:上一次|上期|上次|前一次)(?:动量)?(?:排名|名次)"),
        ("close", r"(?:当日|今天)?收盘价?"),
        ("prev", r"昨收价?"),
        ("flow", r"(?:日|当日|最后一天|末日|今天|全天)?主力(?:资金)?净额"),
        ("net5", r"(?:最近|最后|近)?[五5](?:个有数日|日|个交易日|天)主力净额(?:合计|总和)?"),
        ("positiveDays", r"(?:最近|最后|近)?[五5](?:个有数日|日|个交易日|天)主力净流入天数"),
        ("closed", r"(?:回测)?(?:已)?平仓(?:数|笔数)"),
        ("wins", r"(?:回测)?盈利笔数"),
        ("profit", r"(?:前三季(?:度)?|报告期)?累计归母(?:净利(?:润)?)?"),
        ("cash", r"(?:前三季(?:度)?|报告期)?累计经营(?:净现金|现金流净额)"),
        ("cashQ", r"(?:第三季度|三季度|Q3)?单季经营(?:净现金|现金流净额)"),
        ("profitQ", r"(?:第三季度|三季度|Q3)?单季归母(?:净利(?:润)?)?"),
    ]
    for k, pat in options:
        if re.fullmatch(pat, s):
            return k, ab


def single(s, vals):
    s = s.strip(" ，。？：")
    if not s or re.search("并非|不是|并不|很可能|或许|如果|去年|上年|未必|未超过|没有超过|并未", s):
        return
    m = re.fullmatch(r"(.+?)(?:与|和)(.+?)(同号|异号|同向|方向相反)", s)

    def resolve(x):
        a = atom(x)
        if not a or a[0] not in vals:
            raise ValueError()
        k, ab = a
        return (
            k,
            abs(vals[k]) if ab else vals[k],
            ("绝对值" if ab else "") + LABELS[k] + " " + fmt(abs(vals[k]) if ab else vals[k]),
        )

    if m:
        i, a, x = resolve(m[1])
        j, b, y = resolve(
            m[2]
            + (
                "名次"
                if i in ("prior", "rank")
                and m[2] in ("最近一次", "最新", "前一次", "上次", "上一次", "本期")
                else ""
            )
        )
        if not a * b:
            return
        return (
            (a * b > 0) == (m[3] in ("同号", "同向")),
            x + "，" + y + "，两项" + ("同号" if a * b > 0 else "异号"),
        )
    m = re.fullmatch("(.+?)比(.+?)(更靠前|靠前|靠后|更靠后)", s)
    if m:
        i, a, x = resolve(m[1])
        j, b, y = resolve(
            m[2]
            + (
                "名次"
                if i in ("prior", "rank")
                and m[2] in ("最近一次", "最新", "前一次", "上次", "上一次", "本期")
                else ""
            )
        )
        if {i, j} == {"prior", "rank"}:
            return (a < b if "前" in m[3] else a > b, x + "，" + y + "，名次数字越小越靠前")
    m = re.fullmatch(r"(.+?)(?:为|是)(正|负|正数|负数)", s)
    if m:
        k, a, x = resolve(m[1])
        return (a > 0 if m[2].startswith("正") else a < 0, x)
    m = re.fullmatch(
        r"(?:回测的?)?(?:盈利笔数占已平仓数|平仓胜率)(一半|[0-9.]+%)(以上|以下)[(（]含\1[)）]", s
    )
    if m and "closed" in vals and "wins" in vals:
        a, b = vals["wins"], vals["closed"]
        if b == 0 and a == 0:
            return (None, "已平仓 0 笔，胜率无定义")
        if not (0 < b and 0 <= a <= b):
            return
        t = D("50") if m[1] == "一半" else D(m[1][:-1])
        return (
            a * 100 >= t * b if m[2] == "以上" else a * 100 <= t * b,
            f"已平仓 {b} 笔中盈利 {a} 笔，占 {a * 100 / b:.2f}%",
        )
    m = re.fullmatch(r"(?:回测)?(至少|至多)(已平仓|平仓|盈利)(\d+|[一二三四五六七八九十])笔", s)
    if m:
        s = ("盈利笔数" if m[2] == "盈利" else "平仓数") + m[1] + m[3] + "笔"
    m = re.fullmatch("(.+?)(" + rx + ")(.+)", s)
    if not m:
        return
    i, a, x = resolve(m[1])
    op = ops[m[2]]
    n = re.fullmatch(
        r"([+-]?\d+(?:\.\d+)?|[零一二三四五六七八九十])(%|天|笔|元|股|万元|亿元|名)?", m[3]
    )
    if n:
        if n[2] and UNITS.get(i) != dict(万元="万", 亿元="亿", 元="价格").get(n[2], n[2]):
            return

        b = D(str(CN.get(n[1], n[1])))
        y = "阈值 " + m[3]
    else:
        rhs = m[3].replace("同期", "单季" if i.endswith("Q") else "累计")
        j, b, y = resolve(rhs)
        if UNITS.get(i) != UNITS.get(j):
            return
    return compare[op](a, b), x + "，" + y + "，" + fmt(a) + (
        " > " if a > b else " < " if a < b else " = "
    ) + fmt(b)


def local_proof(q, b, vals):
    if not predicate(q):
        return
    s = re.sub("两(?=天|笔|名|股)", "二", clean(q)).removeprefix(b["name"]).strip("，,。 ")
    s = re.sub(
        r"^(?:只)?(?:判断|核对|验证|验)(?:这一命题|这个说法|这句话|这条|对错|正误)?[，,：:]?", "", s
    )
    parts = re.split("[。？]", s, maxsplit=1)
    if len(parts) > 1 and not re.fullmatch(r"(?:请?先答(?:成立或不成立|对或错))?[。？]?", parts[1]):
        return
    s = parts[0]
    if re.search("或者|还是|任意|并不是|是否不", s):
        return
    try:
        parts = [single(t, vals) for t in re.split("[，,]?(?:且|并且|同时)", s)]
        if not parts or any(t is None for t in parts):
            return
        if any(t[0] is None for t in parts) and not any(t[0] is False for t in parts):
            return
        yes = all(t[0] for t in parts)
        return dict(
            yes=yes,
            render=("成立" if yes else "不成立") + "。" + "；".join(t[1] for t in parts) + "。",
        )
    except (ArithmeticError, ValueError, KeyError):
        return
