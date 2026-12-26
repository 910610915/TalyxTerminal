"""Route explicit single-stock turns while preserving the native graph checkpoint."""

import json
import re
import time

from langchain.agents.middleware import AgentMiddleware, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage

from ..tools import TOOL_CALL
from .verified import report_question


def direct(q):
    route = re.sub(r"20\d\d年", "", q) if report_question(q) else q
    if len(q) > 500 or re.search(
        r"不要|不用|技能|skill|禁止|原版|联网|搜网页|生成|编程|代码实现|画图|打开|创建|编写|下单|执行|运行回测|买入|卖出|设置|添加|修改|持仓建议|历史|昨天|昨日|上周|去年|季度报表|20\d\d[-年/]|截至|截止到|发给|行业对比|美股|港股|基金|指数|ETF|[A-Za-z]+:|/[\w-]+",
        route,
        re.I,
    ):
        return
    if not re.search(
        "热榜|人气榜|飙升榜|炸板|涨停|开板|所属概念|异动|波动|盯盘|资金|新闻|公告|财报|半年报|三季报|收盘价|昨收价|现金|利润|扣非|营收|量价|五分钟|行情|涨跌|涨幅|跌幅|流入|流出|差多少股|差几股|平仓|胜率|因子排名|放量|主力|股价|动量排名",
        q,
    ):
        return
    run_pattern = r"(?<![a-zA-Z0-9_])run-(?:[a-f0-9]{32}|[a-f0-9]{16})(?![a-zA-Z0-9_])"
    runs = re.findall(run_pattern, q)
    without_ids = re.sub(run_pattern, " ", q)
    if len(runs) > 1 or "run-" in without_ids:
        return
    symbols = set(re.findall(r"(?<![a-zA-Z0-9])([0-9]{6}\.(?:SH|SZ|BJ))\b", without_ids.upper(), re.ASCII))
    if len(symbols) != 1 or len(set(re.findall(r"(?<!\d)\d{6}(?!\d)", without_ids))) != 1:
        return
    return dict(symbol=symbols.pop(), **({"runId": runs[0]} if runs else {}))


class SingleStock(AgentMiddleware):
    def __init__(self, turn, executor, research_tool):
        self.executor = executor
        self.research_tool = research_tool
        self.turn = turn

    async def awrap_model_call(self, request, handler):
        if not request.messages:
            return await handler(request)
        last = request.messages[-1]
        q = self.turn["text"].strip()
        # The original Agent appends a materials message even with no shared panel.
        current_id = self.turn["messageId"]
        if isinstance(last, HumanMessage) and last.id in (current_id, "materials_" + current_id):
            args = direct(q)
            if (
                not args
                and re.search(r"差几股|差多少股|差额", q)
                and re.search(r"目标\s*\d+\s*股", q)
            ):
                prior = next(
                    (
                        x
                        for x in reversed(request.messages[:-1])
                        if isinstance(x, HumanMessage)
                        and isinstance(x.content, str)
                        and x.id != current_id
                    ),
                    None,
                )
                if (
                    prior
                    and isinstance(prior.content, str)
                    and not re.search(r"\d{6}", q)
                    and "股" in prior.content
                ):
                    before = direct(prior.content)
                    if before and "runId" not in before:
                        args = dict(**before, context=prior.content)
            if args:
                # Never synthesize a provider tool-call message. Reasoning providers require their
                # own signed reasoning history. Keep only the verified answer in the checkpoint.
                step_id = "call_422_" + self.turn["id"]
                token = TOOL_CALL.set(step_id)
                step = dict(
                    id=step_id,
                    action=self.research_tool.name,
                    title="Agent V4.2.2 · 个股研究",
                    state="running",
                    startedAt=time.time(),
                    finishedAt=None,
                    details=dict(effects=["read"], input=args),
                )
                self.executor.steps()[step_id] = step
                self.executor.show_steps()
                try:
                    raw = await self.research_tool.coroutine(**args)
                    try:
                        data = json.loads(raw)
                    except ValueError:
                        data = None
                    if (
                        isinstance(data, dict)
                        and not data.get("fallback")
                        and data.get("version") == "4.2.2"
                    ):
                        step.update(state="completed")
                        step["details"]["result"] = raw[:2000]
                        notes = " · ".join(str(v) for v in data.get("basis", {}).values())
                        if data.get("mode") == "单项核对":
                            notes = ""
                        text = data["answer"] + ("\n\n" + notes if notes else "")
                        return ModelResponse(result=[AIMessage(content=text)])
                    step.update(state="failed")
                    step["details"]["result"] = "本轮转回原版 Agent"
                except Exception:
                    step.update(state="failed")
                    step["details"]["result"] = "本轮转回原版 Agent"
                finally:
                    TOOL_CALL.reset(token)
                    step.update(finishedAt=time.time())
                    self.executor.show_steps()
                # Drop the optional tool for this retry, with no synthetic prior assistant call.
                remaining = [
                    t
                    for t in request.tools
                    if (
                        t.get("function", {}).get("name", t.get("name"))
                        if isinstance(t, dict)
                        else t.name
                    )
                    != self.research_tool.name
                ]
                return await handler(request.override(tools=remaining))
        return await handler(request)
