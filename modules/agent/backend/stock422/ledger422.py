"""Read-only, one ledger per symbol/day. Every subquestion resolves independently."""

from .engine import measure, number, stamp
from .planner import TOOLS


class Ledger:
    def __init__(self, b, available, fetch):
        self.b = b
        self.available = set(available)
        self.fetch = fetch
        self.attempted = {}
        self.extra = {}
        self.facts = {}
        self.fail = {}
        self.links = {}

    def add(self, topic, owner):
        owners = self.links.setdefault(topic, [])
        if owner not in owners:
            owners.append(owner)
        if topic in self.facts or topic in self.fail:
            return
        try:
            if topic in TOOLS:
                self.attempted[topic] = False
                if topic not in self.available:
                    raise ValueError("来源未开放")
                item = self.fetch(topic)
                if not isinstance(item, dict) or not item:
                    raise ValueError("空响应")
                if (
                    item.get("symbol", self.b["symbol"]) != self.b["symbol"]
                    or item.get("day", self.b["monitor"]["day"]) != self.b["monitor"]["day"]
                ):
                    raise ValueError("资料主体或日期不符")
                self.extra[topic] = item
            self.facts[topic] = self.describe(topic)
            if topic in TOOLS:
                self.attempted[topic] = True
        except (LookupError, TypeError, ValueError, OSError, ArithmeticError) as e:
            self.extra.pop(topic, None)
            self.fail[topic] = str(e)[:60] if isinstance(e, ValueError) else "无法读取或校验该项"

    def describe(self, t):
        b = self.b
        n = lambda k: measure(k, b, self.extra, "")
        if t == "day":
            return (
                f"{b['monitor']['label']} {n('close')} 元，昨收 {n('prev')} 元，当日 {n('day'):+}%"
            )
        if t == "flow":
            return f"{b['intelligence']['basis']} {n('flow'):+} 万元"
        if t == "rank":
            r = b["quant"]
            a = n("rank")
            identity = (
                f"{b.get('name', '')} {b['symbol']}，{r['factor']} 运行已完成（completed），{r['universe']} 个有效排名，"
                if r.get("state") == "completed"
                else ""
            )
            if not r.get("priorDate"):
                return identity + f"{r['last']} 因子截面第 {a} 名，无可比前次名次，并非实盘持仓"
            p = n("prior")
            diff = p - a
            move = ("前进" if diff > 0 else "后退") + str(abs(diff)) + " 位" if diff else "持平"
            return (
                identity
                + f"{r['priorDate']} 第 {p} 名 → {r['last']} 第 {a} 名，{move}，并非实盘持仓"
            )
        if t == "trades":
            a = n("closed")
            w = n("wins")
            if not 0 <= w <= a:
                raise ValueError("平仓样本异常")
            if a == 0:
                return "回测已平仓 0 笔，胜率与损益无可用平仓样本，不能推断实盘仓位"
            pnl = b["backtest"]["pnlCNY"]
            return f"回测已平仓 {a} 笔，盈利 {w} 笔，胜率 {n('winPct'):.2f}%，" + (
                f"合计损益 {number(pnl):+} 元" if pnl != None else "损益缺失"
            )
        if t == "finance" and b["finance"].get("cash") is None:
            return f"累计营收 {n('revenue')}、归母 {n('profit')} 亿元，经营净现金未取得"
        if t == "finance":
            return f"报告期累计营收 {n('revenue')}、归母 {n('profit')}、经营净现金 {n('cash')} 亿元"
        if t == "F":
            return f"报告期归母 {n('profit')}、扣非归母 {n('core')}，归母减扣非 {n('profit') - n('core'):+} 亿元"
        if t == "Q":
            h = self.extra[t]["前一季累计"]
            core = ""
            if b["finance"].get("core") is not None and h.get("core") is not None:
                core = f"，单季扣非归母 {number(b['finance']['core'])}−({number(h['core'])})={n('coreQ')} 亿元，单季归母减扣非 {n('profitQ') - n('coreQ'):+} 亿元"
            return f"该期单季按本期累计减上期累计推算，归母 {n('profit')}−({number(h['profit'])})={n('profitQ')} 亿元，经营净现金 {n('cash')}−({number(h['cash'])})={n('cashQ')} 亿元，营收 {n('revenue') - number(h['revenue'])} 亿元{core}"
        if t == "M":
            v = self.extra[t]["近五个有数日净额万元"]
            a = n("net4")
            last = number(v[-1][1])
            net = n("net5")

            return (
                f"{v[0][0]} 至 {v[-1][0]} 主力净额按日相加，前四日 {a:+} 万元，末日 {last:+} 万元，五日 {net:+} 万元，净流入 {n('positiveDays')} 天，逐日（万元）"
                + "、".join(f"{day} {value:+}" for day, value in v)
            )
        if t == "W":
            w = self.extra[t]
            start, end, p = w["峰值窗口"]
            vol = n("volume")
            avg = n("avgRef")
            if vol < 0:
                raise ValueError("成交量异常")
            ratio = f"{vol / avg:.2f} 倍" if avg else "不能计算"
            return f"绝对波动最大五分钟 {start}–{end}，涨跌 {p}%，成交 {vol} 股，相对此前 {len(w['同窗成交量股'])} 日同窗均量为 {ratio}，当日 {n('day'):+}%"
        if t == "news":
            ev = b["intelligence"]["events"]
            if not ev:
                raise ValueError("无可见事件")
            return "；".join(
                f"{k} 公布 {v['published']}、首次采集 {v['firstSeen']}" for k, v in ev.items()
            )
        raise ValueError("未知来源")

    def pack(self):
        b = self.b
        selected = {k: b[k] for k in ("symbol", "name", "industry")}
        for key, topics in [
            ("monitor", ("day", "W")),
            ("quant", ("rank",)),
            ("backtest", ("trades",)),
            ("finance", ("finance", "Q", "F")),
        ]:
            if self.facts.keys() & set(topics):
                selected[key] = b[key]
        if "finance" in selected and b.get("财报拆解"):
            selected["财报拆解"] = b["财报拆解"]
        if "flow" in self.facts:
            selected["flow"] = b["intelligence"]["basis"]
        if "news" in self.facts:
            selected["events"] = b["intelligence"]["events"]
        if b["intelligence"].get("market_context"):
            rows=b["intelligence"]["market_context"]
            selected["市场背景（仅供参考，解读不证明因果，未命中不等于未发生）"]=rows
            selected["已匹配的同花顺指数名称（按股票代码逐项命中成分名单，仅此数组可作为groups，新闻关键词不算）"]=[
                r["背景"].split(" · ")[1] for r in rows if r["背景"].startswith("行业概念 · ")]
        if "M" in self.facts:
            selected["资金日序列万元"] = self.extra["M"]["近五个有数日净额万元"]
        if "W" in self.facts:
            selected["量价"] = self.extra["W"]
        if "F" in self.facts:
            selected["负债率"] = self.extra["F"].get("资产负债率百分数")
        return dict(核对事实=self.facts, 取证缺口=self.fail, 分问引用=self.links, 原始依据=selected)

    def report(self):
        return dict(
            facts=self.facts,
            failed=self.fail,
            links=self.links,
            reads=self.attempted,
            refs=stamp(self.b, {"base": self.b, **self.extra}),
        )
