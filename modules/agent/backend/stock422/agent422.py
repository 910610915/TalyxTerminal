import ast
import re

from .bridge import REVIEW, RULE
from .engine import verify
from .intent import FIELDS
from .intent import PLAN as FORM
from .intent import request as parse_request
from .ledger422 import Ledger
from .planner import TOOLS, guide
from .repair import direction
from .research import check
from .routing import PLAN, plan, request

GROUPS = {
    "day": "day close prev",
    "W": "peak volume maxRef avgRef",
    "M": "net5 net4 positiveDays",
    "flow": "flow",
    "trades": "wins closed winPct pnl lastWin lossMax",
    "rank": "rank prior improve",
    "Q": "profitQ cashQ coreQ",
    "F": "core",
    "finance": "profit cash revenue",
    "news": "seen",
}
DRAFT = """逐个检查分问和前提。若前提可纠正，先指出相反事实。为真正缺失的关键数据选可追加中的键，够用不查。返回 {"idea":"简要证据、反例或缺口","fetch":[]}。"""
CRITIC = """检查是否答全原问，尤其是否误把一问结果用于另一问。核对日期、量纲、算式与叙述，逐项指出需纠正的错误，标记不能证明的因果。输出 {"review":"审查结果，限150字"}。"""
SYNTH = """请给用户写一个连贯简短的中文回答，避免研究术语。按原问题逐一回应，首先给出核实后的结论和关键数字，错误前提要明确纠正并给正确的事实。不能只输出“成立”“不足”。报告时点、不同口径、关键反例和能区分两种解释的下一步按需说明。只引用已给资料。不要臆测新闻内容、买卖主体、持仓、未来行情。不同区间不能推断因果或持续性。单季是累计相减的推算。只把有数据支撑的陈述写入answer，不使用原始字段名。因果、动机及风险推测只放在limits，明确无法确认和所缺资料。回答要具体，不铺陈无关行情。
按分问顺序返回 {"answer":"自然语言的事实和解释，尽量在220字内","covered":[1,2],"limits":"针对性的限制、替代解释或下一步，限90字"}。"""


def short(z):
    return z.strip() if isinstance(z, str) else ""


def trim_claim(text):
    # Guard individual clauses only. Keep independent facts even when an explanation is rejected.
    bad = re.compile(
        "必然|肯定会|足以证明|证实了|唯一原因|说明.{0,6}主力(正在|已)|确认.{0,6}(扫货|吸筹|出货)|直接导致|就是因为|证明.{0,6}泄露|一定是|必涨|必跌"
    )
    clauses = re.split(r"(?<=[。！？；])", text)
    kept = []
    removed = []
    for line in clauses:
        (
            removed
            if bad.search(line) and not re.search("不能|无法|不足以|没有证据|不代表|不等于", line)
            else kept
        ).append(line)
    return "".join(kept), removed


def closed(q):
    # The fast verifier only receives explicit, closed propositions, never a list of questions.
    if re.search(
        "为什么|为啥|能否说明|解释|怎么|多少|情况|影响|原因|然后|分别|另外|顺便|分析|[？?].+|建议|谁|如何|怎样|接下来",
        q,
    ):
        return False
    return bool(
        re.search(
            "只判|只需判断|核实以下命题|判断正误|只验|只核对|只判断|只回答是|是否成立|以下说法|恰好.{1,3}项|至少.{1,3}项为|任一成立|只看方向",
            q,
        )
        or (
            re.search(
                r"(?:高于|超过|不少于|低于|小于|大于|等于|至少|不超过|不低于|不到|倒退|后退|前进|上升|下滑|多于|少于)\s*[\d一二三四五六七八九十]+(?:\.\d+)?(?:%|笔|名|位|亿|万元|亿元|天)?(?:吗|么)?[。?？]?$",
                q,
            )
            and not re.search("、|并|且|以及|还是|然后|同时|和|还有|告诉|是否.*是否", q)
        )
    )


def fixed(q, raw, b, available, fetch):
    p = direction(q) or raw
    if p.get("mode") != "判断" or not p.get("tests"):
        return
    for s in p["tests"]:
        if not isinstance(s, str) or len(s) > 135:
            return
        if not any(
            isinstance(x, ast.Name) and x.id in FIELDS and x.id != "unknown"
            for x in ast.walk(ast.parse(s, mode="eval"))
        ):
            return
    out = verify(q, b, p, available, fetch)
    check(out["flags"], out["rule"], out["verdict"])
    if out["verdict"] == "不足":
        return
    nums = "，".join(f"{FIELDS[k]} {v}" for k, v in out["values"].items())
    n = len(out["tests"])
    reason = ""
    if n > 1:
        reason = f"已确认 {out['flags'].count(True)} 项成立，{out['flags'].count(False)} 项不成立，{out['flags'].count(None)} 项未判定。"
    return dict(
        text={"成立": "成立", "错误": "不成立"}[out["verdict"]] + "。" + reason + nums + "。",
        mode="计算核验",
        plan=p,
        proof=out,
        reads={t["key"]: t["ok"] for t in out["trace"]},
    )


def choose(q, raw):
    p = plan(q, raw)
    if (
        p["clarify"]
        and re.search("之前那|我说的|原来那|以前那|之前的那", q)
        and not re.search("另外|顺便|同时", q)
    ):
        p.update(topics=[], parts=[])
    if re.search("这个信号|那个信号|这次提醒|这个异动|这条提示", q) and not re.search(
        "动量|平仓|五分钟|涨幅|资金|放量", q
    ):
        p.update(
            topics=[],
            parts=[],
            clarify="你指的是哪条信号，出现在什么时间？",
            why="量价提醒和策略选股的判断依据不同。",
        )
    if (
        re.search("跟不跟|联动|相关性|同步吗", q)
        and re.search("油价|金价|汇率|大盘|指数|板块|同行", q)
        and not re.search("最近.{0,2}天|近.{0,2}日|月|今日|今天|当天|小时|分钟|日线|周线", q)
    ):
        p.update(
            topics=[],
            parts=[],
            clarify="请指定对照品种、观察周期和时间范围，例如最近一个月的日涨跌幅？",
            why="短时同涨跌和长期相关性不同，还需要双方同一时间的行情。",
        )
    if p["topics"] and re.search("砸|跑的人|那一下|冲那|一波涨", q) and "W" not in p["topics"]:
        p["topics"].append("W")
    return p


def render(plan, book, final):
    answer, removed = trim_claim(short(final.get("answer")))
    limits, more = trim_claim(short(final.get("limits")))
    removed += more
    keys = list(book.facts)
    covered = final.get("covered")
    covered = covered if isinstance(covered, list) else []
    if (
        not answer
        or not re.search(r"\d", answer)
        or answer.strip("。") in ["成立", "不足", "错误", "不成立"]
    ):
        answer = "。".join(book.facts.values()) + "。" if keys else "目前缺少可验证的资料。"
    else:
        for i, part in enumerate(plan["parts"], 1):
            if i not in covered:
                for k in part["topics"]:
                    if k in book.facts and book.facts[k] not in answer:
                        answer += book.facts[k] + "。"
    if book.fail:
        answer += "未核实的资料包括" + "、".join(TOOLS.get(k, k) for k in book.fail) + "。"
    if removed or plan.get("cause") and not limits:
        limits += "现有材料无法确认具体原因或交易意图。"
    return answer + limits + plan["clarify"], removed


async def research(q, symbol, day, b, available, fetch, ask, header="", load=None):
    if b.get("symbol") != symbol or b.get("monitor", {}).get("day") != day:
        return dict(text="代码或交易日不匹配，已停止。", mode="拒绝错配", reads={})
    cache = {}

    def once(k):
        if k not in cache:
            v = fetch(k)
            if (
                not isinstance(v, dict)
                or v.get("symbol", symbol) != symbol
                or v.get("day", day) != day
            ):
                raise ValueError("补充证据主体或日期不符")
            cache[k] = v
        return cache[k]

    if closed(q):
        raw = await ask("parse", FORM, parse_request(q))
        try:
            if load and isinstance(raw.get("tests"), list):
                await load(
                    [
                        k
                        for k, fields in GROUPS.items()
                        if set(re.findall(r"[a-zA-Z]+", str(raw["tests"]))) & set(fields.split())
                    ]
                )
            proof = fixed(q, raw, b, available, once)
            if proof:
                return proof
        except (ValueError, LookupError, SyntaxError, ArithmeticError, TypeError):
            pass
    market_question=bool(b.get("market_context_enabled") and re.search(r"热榜|人气榜|热度排名|飙升榜|涨停|炸板|开板|板块|行业|概念|异动",q))
    if market_question and load:
        await load(["market_context"])
    has_market=market_question and bool(b.get("intelligence",{}).get("market_context"))
    rule="已接入同花顺小时热榜、日热榜、小时飙升榜、涨停炸板、成分名单和异动解读。仅问这些时用news。rank仅指量化因子排名，不是热榜。用户未指定其他平台时按同花顺说明具体窗口，不要追问平台。" if has_market else ""
    raw = await ask("scope", PLAN+rule, request(q, b))
    p = choose(q, raw)
    if has_market and not re.search("因子|量化|动量|策略|回测|选股|收益率排名|涨幅排名|其他平台|东方财富|雪球",q):
        for part in [p,*p["parts"]]:
            part["topics"]=list(dict.fromkeys("news" if k=="rank" else k for k in part["topics"]))
        if "news" not in p["topics"]:
            p["topics"].append("news")
        if not p["parts"]:
            p["parts"]=[{"ask":q,"topics":["news"]}]
        if re.search("热榜|人气榜|同花顺",p["clarify"]) and not re.search("哪天|哪年|时间范围",p["clarify"]):
            p["clarify"]=""
    if not p["topics"]:
        return dict(text=p["clarify"] + p["why"], plan=p, mode="先澄清", reads={})
    if load:
        await load(p["topics"])
    book = Ledger(b, available, once)
    for i, part in enumerate(p["parts"], 1):
        for k in part["topics"]:
            book.add(k, i)
    for k in p["topics"]:
        if k not in book.links:
            book.add(k, "补核")
    sys = header + "\n" + guide(p) + "\n" + RULE
    if has_market:
        sys+="\n"+rule+"成分核验只接受已匹配名单，关键词不是成分证据。给出匹配指数名称。采样与收录时间分开，禁止把盘后证据倒推为盘中原因。"
    msg = {
        "原问": q,
        "行情及报告口径": b.get("context", {}),
        "交易日": b["monitor"]["day"],
        "核实前提": p["premise"],
        "子问题": [s["ask"] for s in p["parts"]],
        "待用户确认": p["clarify"],
        **book.pack(),
    }
    draft = await ask(
        "draft",
        sys + DRAFT,
        {
            **msg,
            "可追加": {
                k: v for k, v in TOOLS.items() if k not in book.attempted and k in available
            },
        },
    )
    follow = draft.get("fetch")
    if isinstance(follow, list):
        if load:
            await load([k for k in follow[:2] if isinstance(k, str) and k in TOOLS])
        for k in follow[:2]:
            if isinstance(k, str) and k in TOOLS and k not in book.attempted:
                book.add(k, "追加")
    msg.update(book.pack())
    msg["行情及报告口径"] = b.get("context", {})
    msg["初稿"] = draft.get("idea")
    review = await ask("review", sys + REVIEW + CRITIC, msg)
    final = await ask("final", sys + SYNTH, {**msg, "独立复核": review.get("review")})
    text, removed = render(p, book, final)
    return dict(
        text=text,
        mode="分问研究" if len(p["parts"]) > 1 else "研究",
        plan=p,
        removed=removed,
        **book.report(),
    )
