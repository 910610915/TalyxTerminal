"""Natural-language planning. Only the question and catalog go to the router."""

import re

from .planner import DESCRIPTIONS

TOPICS = {
    "day": "当日涨跌和价格",
    "flow": "当天主力净额",
    "M": "连续性或多日资金，含当日",
    "W": "盘中最剧烈五分钟、同窗量及当天涨跌",
    "news": "事件及其时点",
    "finance": "报告期利润现金等累计值",
    "Q": "最近单季利润和现金等，需上期累计",
    "F": "扣非与资产负债率",
    "rank": "动量排名变化与候选门槛",
    "trades": "策略平仓笔数和盈亏",
}
PLAN = """你负责识别中文随口问的股票问题。仅输出 JSON {"clarify":"","reason":"","parts":[{"ask":"用户的独立问题","topics":["day"]}],"skills":[],"premise":"核查用户预设或空串","cause":false}。不要给股票结论。
用户若用不明确的指代或关键目标缺失，比如价位、成本、个人仓位、期限、和谁比、哪种操作/指标/信号、是否适合个人等，先写一句可直接发给用户的短追问clarify，提供最可能的选项，reason一句解释为什么不同口径会改变判断。不要自己预设具体时间、操作、价格、参照物。没有明确可独立回答部分时parts=[]，等补充后再查。不要假装执行通知或交易。
如果问题本身清楚只是数据源能力有限，或者存在可检验的错误前提，先核对事实，不用要求用户先证明。问今天为什么涨或跌，先核涨跌。关于盘中那一波且没指定时间可以选绝对波动最大五分钟并注明假设。有关行情和公司业绩的口语可以明确解释口径后回答。用户追问连续性或去掉今天需M，单季和最近一季必需Q，质量与非经常项宜补F，窗口放量需W，历史策略表现需trades。排名与实际持有不同。
parts拆为独立子问，每问选择所需最少topics，避免把多个问句并成一个真假判断。不要遗漏前提核实。可选最多4个skills。cause表示涉及因果、意图或交易主体推断。"""
PLAN += """页面只提供股票代码和可用入口。交易日以实际行情为准，财报核对最新披露期。若询问排名、回测且未选运行，请询问运行名称或编号；绝不能假定策略、排名门槛或账户。量价和现金流问题要查所需数据。"""


def request(q, b):
    return dict(
        问题=q, 股票=b["symbol"], 可查运行=b.get("runId"), 资料目录=TOPICS, 技能=DESCRIPTIONS
    )


def plan(q, raw):
    def txt(x):
        return x.strip()[:170] if isinstance(x, str) else ""

    def seq(x):
        return x if isinstance(x, list) else []

    parts = []
    for item in seq(raw.get("parts"))[:8]:
        if not isinstance(item, dict):
            continue
        topics = list(
            dict.fromkeys(s for s in seq(item.get("topics")) if isinstance(s, str) and s in TOPICS)
        )
        if topics:
            parts.append(dict(ask=txt(item.get("ask")) or q, topics=topics))
    clarify = txt(raw.get("clarify"))
    if clarify in ["无", "否", "不需要", "无需澄清"]:
        clarify = ""
    if clarify and not clarify.endswith(("？", "?")):
        clarify = clarify.rstrip("。") + "？"
    explicit = (
        re.search(r"单季|最近.{0,3}季", q)
        and re.search(r"扣非", q)
        or re.search(r"五分钟|5分钟", q)
        and re.search(r"新闻|公告", q)
        and "资金" in q
    )
    if clarify and not parts and not explicit:
        return dict(parts=[], why=txt(raw.get("reason")), clarify=clarify, topics=[], skills=[])
    hints = []
    for key, regex in [
        ("Q", r"单季|第三季|三季度单|最近.{0,3}季|上个季度|拆.{0,4}季|Q3"),
        ("news", r"新闻|公告|消息面"),
        ("F", r"扣非|非经常|盈利质量|利润.{0,5}水分"),
        ("W", r"放量|缩量|量比|同窗|五分钟|5分钟|盘中.{0,4}波动"),
        ("M", r"五个有|近五日|净流入天数|剔除当日|前四日|连续.{0,5}流[入出]|资金.{0,6}持续"),
        ("trades", r"平仓|全赢|胜率|全亏"),
        ("rank", r"动量|名次|排名"),
    ]:
        if re.search(regex, q, re.I):
            hints.append(key)
    if not parts and not hints:
        return dict(
            parts=[],
            why="目前无法明确研究对象。",
            clarify="你更关心价格走势、资金、业绩，还是策略表现？",
            topics=[],
            skills=[],
        )
    topics = list(dict.fromkeys([k for p in parts for k in p["topics"]] + hints))
    skills = list(
        dict.fromkeys(k for k in seq(raw.get("skills")) if isinstance(k, str) and k in DESCRIPTIONS)
    )[:4]
    for key, skill in [
        ("W", "volume-study"),
        ("M", "multi-flow"),
        ("F", "cash-quality"),
        ("Q", "cash-quality"),
        ("news", "event-clock"),
        ("rank", "factor-research"),
        ("trades", "backtest-diagnose"),
    ]:
        if key in topics and skill not in skills and len(skills) < 4:
            skills.append(skill)
    return dict(
        parts=parts,
        topics=topics,
        skills=skills or ["research-discipline"],
        clarify=clarify,
        why=txt(raw.get("reason")),
        premise=txt(raw.get("premise")),
        cause=raw.get("cause") is True,
    )
