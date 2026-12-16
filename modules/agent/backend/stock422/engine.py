"""Bounded, read-only arithmetic for A-share research. No arbitrary expression evaluation."""

import ast
import math
import operator as op
import re
from datetime import datetime
from decimal import Decimal as D
from decimal import DecimalException

from .bridge import stamp
from .intent import FIELDS

DEP = dict(
    cashQ="Q",
    profitQ="Q",
    coreQ="Q",
    net4="M",
    net5="M",
    positiveDays="M",
    core="F",
    volume="W",
    avgRef="W",
    maxRef="W",
)
UNITS = {
    k: u
    for u, keys in {
        "亿": "profit cash core coreQ cashQ profitQ revenue",
        "万": "net4 net5 flow",
        "元": "lossMax pnl",
        "价格": "close prev",
        "笔": "closed wins",
        "名": "rank prior improve",
        "股": "volume avgRef maxRef",
        "%": "winPct day peak",
        "天": "positiveDays",
        "分钟": "seen",
        "标志": "lastWin",
    }.items()
    for k in keys.split()
}
OPS = {
    ast.Gt: op.gt,
    ast.GtE: op.ge,
    ast.Lt: op.lt,
    ast.LtE: op.le,
    ast.Eq: op.eq,
    ast.NotEq: op.ne,
}
LABEL = {True: "成立", False: "错误", None: "不足"}


def number(x):
    if type(x) not in (int, float, D) or not math.isfinite(x):
        raise ValueError("数据缺失")
    return D(str(x))


def measure(name, b, extra, question):
    a = b["backtest"]
    r = b["quant"]
    m = b["monitor"]
    f = b["finance"]
    i = b["intelligence"]
    day = m["day"]
    if name == "unknown":
        raise ValueError("材料未覆盖该条件")
    if name == "seen":
        when = datetime.fromisoformat(i["events"]["E1"]["firstSeen"])
        return D(str((when - datetime.fromisoformat(day)).total_seconds())) / 60
    if name in ("rank", "prior", "improve"):
        if r["last"] > day or name != "rank" and r["priorDate"] >= r["last"]:
            raise ValueError("排名日期异常")
        return (
            number(r["rank"])
            if name == "rank"
            else number(r["priorRank"]) - (number(r["rank"]) if name == "improve" else 0)
        )
    if name in ("closed", "wins", "pnl", "winPct", "lastWin", "lossMax"):
        if a["end"] > day:
            raise ValueError("回测截止日越界")
        if name in ("closed", "wins", "pnl"):
            return number(a["pnlCNY" if name == "pnl" else name])
        n = number(a["closed"])
        w = number(a["wins"])
        if not n or not 0 <= w <= n:
            raise ValueError("没有有效成交样本")
        if name == "winPct":
            return 100 * w / n
        if name == "lastWin" and w in (0, n):
            return D(int(w == n))
        if name == "lossMax" and n == 1:
            return max(D(0), -number(a["pnlCNY"]))
        raise ValueError("缺逐笔成交损益")
    if name in ("profit", "cash", "revenue", "profitQ", "cashQ", "coreQ", "core"):
        if f["notice"] > day:
            raise ValueError("财报尚未发布")
        if name == "core":
            return number(extra["F"]["扣非归母亿元"])
        if name.endswith("Q"):
            return number(f[name[:-1]]) - number(extra["Q"]["前一季累计"][name[:-1]])
        return number(f[name])
    if name == "flow":
        if i.get("flowDate") != day:
            raise ValueError("资金日期错位")
        return number(i["mainNetWan"])
    if name in ("net5", "net4", "positiveDays"):
        rows = extra["M"]["近五个有数日净额万元"]
        dates = [k for k, v in rows]
        if len(rows) != 5 or sorted(set(dates)) != dates or dates[-1] > day:
            raise ValueError("资金序列错位")
        series = [number(v) for k, v in rows]
        if name == "positiveDays":
            return D(sum(v > 0 for v in series))
        return sum(series[:-1] if name == "net4" else series)
    if name in ("peak", "volume", "maxRef", "avgRef"):
        clocks = re.findall(r"\d{1,2}[:：]\d{2}", question)
        if clocks and clocks[-1].replace("：", ":").zfill(5) != m["at"]:
            raise ValueError("指定时段与可用窗口不匹配")
        if name == "peak" and not clocks:
            return number(m["strongest5mPct"])
        w = extra["W"]
        lo, hi, pct = w["峰值窗口"]
        v1, v2 = map(number, w["起止收价"])
        if (
            hi != m["at"]
            or (len(clocks) > 1 and clocks[-2].replace("：", ":").zfill(5) != lo)
            or v1 <= 0
            or v2 <= 0
            or abs((v2 / v1 - 1) * 100 - number(pct)) > D(".002")
            or number(pct) != number(m["strongest5mPct"])
        ):
            raise ValueError("窗口不符")
        if name == "peak":
            return number(pct)
        if name == "volume":
            return number(w["五分钟量股"])
        ds = w["基准交易日"]
        v = list(map(number, w["同窗成交量股"]))
        if not v or len(ds) != len(v) or min(v) < 0 or ds != sorted(set(ds)) or ds[-1] >= day:
            raise ValueError("同窗基准不完整")
        return max(v) if name == "maxRef" else sum(v) / len(v)
    if name in ("day", "prev", "close"):
        return number(m["dayPct" if name == "day" else name])
    raise ValueError("未知字段")


def expr(node, get):
    if isinstance(node, ast.Name) and node.id in FIELDS:
        return get(node.id), UNITS.get(node.id)
    if isinstance(node, ast.Constant):
        return number(node.value), None
    if isinstance(node, ast.UnaryOp) and type(node.op) in (ast.USub, ast.UAdd):
        x, u = expr(node.operand, get)
        return (-x if isinstance(node.op, ast.USub) else x), u
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "abs"
        and not node.keywords
        and len(node.args) == 1
    ):
        x, u = expr(node.args[0], get)
        return abs(x), u
    if isinstance(node, ast.BinOp):
        x, u = expr(node.left, get)
        y, v = expr(node.right, get)
        if isinstance(node.op, ast.Mult) and not (u and v):
            return x * y, u or v
        if isinstance(node.op, ast.Div) and (u == v or not v):
            return x / y, None if v else u
        if type(node.op) in (ast.Add, ast.Sub) and (not u or not v or u == v):
            return (x + y if type(node.op) == ast.Add else x - y), u or v
    raise ValueError("不支持的运算或量纲")


def parse(s):
    if not isinstance(s, str) or len(s) > 135:
        raise ValueError("条件长度")
    n = ast.parse(s.strip(), mode="eval").body
    if len(list(ast.walk(n))) > 38:
        raise ValueError("复杂度")
    return n


def evaluate(n, get):
    if isinstance(n, ast.Compare) and len(n.ops) == 1 and type(n.ops[0]) in OPS:
        a, b = n.left, n.comparators[0]
        if (
            isinstance(a, ast.BinOp)
            and isinstance(a.op, ast.Mult)
            and isinstance(b, ast.Constant)
            and number(b.value) == 0
        ):
            return OPS[type(n.ops[0])](expr(a.left, get)[0] * expr(a.right, get)[0], 0)
        x, u = expr(a, get)
        y, v = expr(b, get)
        if u and v and u != v:
            raise ValueError("比较量纲不一致")
        return OPS[type(n.ops[0])](x, y)
    if (
        isinstance(n, ast.Call)
        and not n.keywords
        and isinstance(n.func, ast.Name)
        and n.func.id in ("same", "opposite")
        and len(n.args) == 2
    ):
        a, b = [expr(z, get)[0] for z in n.args]
        return a * b > 0 if n.func.id == "same" else a * b < 0
    raise ValueError("缺少可验证的谓词")


def merge(flags, rule):
    if not flags:
        raise ValueError("缺少子条件")
    yes = flags.count(True)
    n = len(flags)
    if rule == "all":
        rule = ">=" + str(n)
    if rule == "any":
        rule = ">=1"
    m = re.fullmatch("(>=|<=|==)([0-9]+)", rule)
    if not m:
        raise ValueError("未知逻辑")
    test = {">=": op.ge, "<=": op.le, "==": op.eq}[m[1]]
    possible = {test(i, int(m[2])) for i in range(yes, yes + flags.count(None) + 1)}
    return possible.pop() if len(possible) == 1 else None


def normalize(q, plan):
    ts = plan.get("tests")
    rule = plan.get("rule", "all")
    if (
        not isinstance(ts, list)
        or not 1 <= len(ts) <= 8
        or not all(isinstance(t, str) for t in ts)
        or not isinstance(rule, str)
    ):
        raise ValueError("计划不完整")
    ts = [s.strip().replace("≥", ">=").replace("≤", "<=").replace("≠", "!=") for s in ts]
    if len(ts) == 1:
        m = re.search(r"(不等于|并非|不为|不是|等于)\s*(\d+)(?:笔|次)?[。！]?$", q)
        if m and re.fullmatch(r"(closed|wins|rank)\s*[!=]=\s*\d+", ts[0]):
            ts[0] = re.split("[!=]", ts[0])[0].strip() + ("==" if m[1] == "等于" else "!=") + m[2]
    if len(set(ts)) != len(ts):
        raise ValueError("重复条件")

    if "分钟" in q and "成交金额" in q and re.search("那一分钟|哪一分钟|每分钟|逐分", q):
        raise ValueError("只有窗口合计，缺逐分钟成交金额")
    if re.search("分钟内主力|窗口内资金", q) and any("flow" in t for t in ts):
        raise ValueError("缺分钟资金")
    return ts, rule


def verify(q, b, plan, available, fetch):
    ts, rule = normalize(q, plan)
    nodes = [parse(s) for s in ts]
    failed = set()
    needs = {}
    extra = {}
    pending = {}
    trace = []
    values = {}
    errors = {}
    flags = [None] * len(ts)
    for j, n in enumerate(nodes):
        names = {v.id for v in ast.walk(n) if isinstance(v, ast.Name) and v.id in FIELDS}
        needs[j] = {DEP[k] for k in names if k in DEP}
        if "peak" in names and re.search(r"\d[:：]\d", q):
            needs[j].add("W")
        pending[j] = names

    def get(k):
        if k not in values:
            values[k] = measure(k, b, extra, q)
        return values[k]

    for _turn in range(5):
        for j in list(pending):
            if needs[j] - extra.keys() - failed:
                continue
            pending.pop(j)
            try:
                # If all trades were non-winning, one loss cannot exceed the aggregate loss.
                n = nodes[j]
                if (
                    re.fullmatch(r"lossMax\s*>\s*\d+(\.\d+)?", ts[j])
                    and get("closed") > 0
                    and get("wins") == 0
                    and -get("pnl") <= number(n.comparators[0].value)
                ):
                    flags[j] = False
                else:
                    flags[j] = evaluate(n, get)
            except (
                KeyError,
                ValueError,
                TypeError,
                IndexError,
                DecimalException,
                ZeroDivisionError,
            ) as exc:
                errors[j] = (
                    ("未取得资料 " + ",".join(sorted(needs[j] & failed)))
                    if needs[j] & failed
                    else str(exc)
                )
        outcome = merge(flags, rule)
        if outcome is not None or not pending:
            break
        candidates = {
            key: sum(key in needs[j] for j in pending)
            for key in set.union(*(needs[j] for j in pending)) - extra.keys() - failed
        }
        if not candidates:
            break
        key = min(candidates, key=lambda k: (-candidates[k], k))
        try:
            if key not in available:
                raise LookupError()
            item = fetch(key)
            if not isinstance(item, dict) or not item:
                raise ValueError()
            extra[key] = item
        except (LookupError, TimeoutError, ValueError, OSError, TypeError):
            failed.add(key)
        trace.append(
            dict(key=key, ok=key in extra, depends=[j + 1 for j in pending if key in needs[j]])
        )
    reasons = {j: "已足以判定，未继续取证" for j in pending} | errors
    return dict(
        tests=ts,
        rule=rule,
        flags=flags,
        verdict=LABEL[outcome],
        values={
            k: str(v.normalize()) if not v.is_finite() else format(v, "f")
            for k, v in values.items()
        },
        errors=reasons,
        trace=trace,
        refs=stamp(b, {"base": b, **extra}),
    )
