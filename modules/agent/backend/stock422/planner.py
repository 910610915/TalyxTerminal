"""Curated local read-only research skills."""

from __future__ import annotations

from pathlib import Path

from .catalog import METHODS

# Only locally adapted, read-only instructions. Never resolve a path from model output.
LOCAL = Path(__file__).parent / "skills"
METHOD = dict(METHODS)
for name in ("event-clock", "thin-sample", "scope", "thesis-check"):
    METHOD[name] = (LOCAL / name / "SKILL.md").read_text("utf8").split("---")[-1].strip()
METHOD.update(
    {
        "flow-window": "把资金覆盖区间和价格区间列为两列，按提问的两个对象比较方向。允许比较不同周期的符号，但无法从较长周期推断内部资金路径。先说对哪一段，再讨论全天收盘。",
        "cash-quality": "用同口径利润、扣非和经营现金流核实差异。金额统一；只对相邻累计期作差；不从差额直接推断回款、造假或利润来源。金融业不用普通企业盈现比判定健康。",
        "volume-study": "核实窗口首尾、五分钟成交股数和同窗均量基准天数，区分相对放量与主动买入。少量历史样本不能支持显著性。",
        "multi-flow": "检查有数日区间、净流入天数、总额与最近一天。不把合计为正说成连续净流入。不把日净额解释为某类机构指令。",
    }
)
DESCRIPTIONS = {
    "data-routing": "主体单位",
    "minute-analysis": "分时异动",
    "corporate-events": "公告主体",
    "event-driven": "事件与行情关联",
    "factor-research": "因子排名",
    "backtest-diagnose": "回测与持仓",
    "research-discipline": "命题与证据",
    "investor-lenses": "替代解释",
    "thesis-tracker": "异议复核",
    "report-generate": "综合简报",
    "event-clock": "消息时间",
    "thin-sample": "小样本",
    "scope": "跨市场归属",
    "thesis-check": "反证",
    "flow-window": "量价资金区间",
    "cash-quality": "利润、现金与季度拆分",
    "volume-study": "同窗放量",
    "multi-flow": "多日资金",
}
assert METHOD.keys() == DESCRIPTIONS.keys()

TOOLS = {
    "F": "财报累计原值、扣非、资产负债率",
    "Q": "上期累计，用于季度拆分",
    "W": "最强五分钟首尾价、同窗量和样例区间",
    "M": "五个有数日的资金、流入天数和总额",
}


def guide(plan):
    return (
        "\n".join(METHOD[k] for k in plan["skills"] if k in METHOD)
        + """
研究计划是线索，原问题和原始证据优先。先匹配被问的对象、区间和比较符，再代入数值；明确两边分别是什么。缺少建立因果的证据和已证伪不同。若有明确相反的同口径数值，才可数值证伪。题目未问的结论不可替代原问题。"""
    )
