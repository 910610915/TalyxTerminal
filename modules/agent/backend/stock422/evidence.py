"""Typed TALYX action responses -> per-question evidence. Never use lab files or implicit run IDs."""

import asyncio
import math
from datetime import datetime, timedelta, timezone
from decimal import Decimal

CN = timezone(timedelta(hours=8))


def local_time(ms):
    return datetime.fromtimestamp(ms / 1000, CN).isoformat(timespec="seconds")


def scale(v, divisor):
    if type(v) in (int, float) and math.isfinite(v):
        return float(Decimal(str(v)) / divisor)


class Evidence:
    def __init__(self, symbol, run_id, call, *, market_context=False):
        self.market_context=market_context
        self.call = call
        self.symbol = symbol
        self.run_id = run_id
        self.report = None
        self.extra = {}
        self.done = set()
        self.sections = {}
        self.today = datetime.now(CN).date().isoformat()
        self.context = {}
        self.b = dict(
            name=symbol,
            symbol=symbol,
            industry=None,
            runId=run_id,
            monitor=dict(day=self.today),
            intelligence=dict(events={}),
            quant={},
            backtest={},
            finance={},
            context=self.context,
        )

        if market_context:
            self.b["market_context_enabled"]=True

    async def load(self, topics):
        groups = []
        for t in topics:
            key = {
                "W": "watch",
                "day": "watch",
                "flow": "intel",
                "M": "intel",
                "news": "intel",
                "finance": "reports",
                "Q": "reports",
                "F": "reports",
                "rank": "runs",
                "trades": "runs",
            }.get(t)
            if (
                key
                and key not in groups
                and (key == "intel" or key not in self.done or (t == "W" and "W" not in self.extra))
            ):
                groups.append(key)

        async def one(key):
            try:
                if key == "watch":
                    await self.watch("W" in topics)
                elif key == "market_context":
                    try:
                        async def collect():
                            cursor=None
                            rows=[]
                            seen=set()
                            while True:
                                page=await self.stock("intelligence_page",kind=key,limit=24,**({"cursor":cursor} if cursor else {}))
                                if page.get("kind")!=key:
                                    raise ValueError("栏目不一致")
                                if page.get("note"):
                                    self.context[key]=page["note"]
                                now=datetime.now(CN).timestamp()*1000
                                rows.extend(dict(背景=r["title"][:320],采样=local_time(r["at"]),收录=local_time(r["availableAt"]),来源=r["provider"])
                                            for r in page["rows"] if 0<r["at"]<=now and 0<r["availableAt"]<=now)
                                cursor=page.get("nextCursor")
                                if not cursor:
                                    return rows
                                if cursor in seen or len(seen)>=64:
                                    raise ValueError("分页游标异常")
                                seen.add(cursor)
                        rows=await asyncio.wait_for(collect(),9.0)
                        if rows:self.b["intelligence"][key]=rows
                    except Exception:
                        self.context[key] = "市场背景数据暂不可用，本次分析未引用该栏目"
                elif key == "reports":
                    from .verified import load_report

                    await load_report(self)
                elif key == "intel":
                    await self.intel(topics)
                else:
                    await getattr(self, key)()
            except (TimeoutError, ValueError, LookupError, ArithmeticError, TypeError, OSError):
                self.context[key] = "数据未取得或未通过核对"
            self.done.add(key)

        if self.market_context and set(topics) & {"W","day","news","market_context"} and "market_context" not in self.done:
            self.done.add("market_context")
            groups.append("market_context")
        await asyncio.gather(*(one(k) for k in groups))
        intel = self.b["intelligence"]
        if intel.get("flowDate") and intel["flowDate"] != self.b["monitor"]["day"]:
            self.context["资金日期"] = "当日资金与行情日期不一致，不作同日比较"

    async def stock(self, name, **args):
        result = await self.call("market.read_" + name, dict(symbol=self.symbol, **args))
        if result.get("symbol") != self.symbol:
            raise ValueError("股票错配")
        return result

    async def watch(self, minutes):
        d = await self.stock("monitor_snapshot", minutes=minutes)
        if not d.get("asOf"):
            raise ValueError()
        now = local_time(d["asOf"])
        price, prev = d["price"], d["prevClose"]
        if not price or not prev or min(price, prev) <= 0:
            raise ValueError()
        self.b["name"] = d.get("name") or self.symbol
        label = "收盘" if now[11:16] >= "15:00" else "盘中最新价"
        self.context["行情"] = now + " " + d["source"] + " " + label
        self.b["monitor"].update(
            day=now[:10],
            close=price,
            prev=prev,
            dayPct=round((price / prev - 1) * 100, 4),
            label=label,
            tracked=d["tracked"],
            recentAlertTimes=[local_time(v) for v in d["alertTimes"]],
        )
        w = d.get("window")
        if w:
            self.b["monitor"].update(at=w["end"], strongest5mPct=w["percent"])
            self.extra["W"] = {
                "峰值窗口": [w["start"], w["end"], w["percent"]],
                "起止收价": w["prices"],
                "五分钟量股": w["shares"],
                "基准交易日": w["referenceDays"],
                "同窗成交量股": w["referenceShares"],
            }
            self.context["窗口"] = (
                "新浪已完成连续交易分钟，按绝对涨跌幅，同一时段对照，剔除午休、尾盘集合竞价"
            )

    async def reports(self):
        d = await self.stock("fundamentals")
        rows = sorted(
            [
                x
                for x in d["rows"]
                if x["currency"] == "CNY"
                and x["periodScope"] == "cumulative"
                and x["periodEnd"] <= x["reportedDate"] <= self.today
            ],
            key=lambda x: x["periodEnd"],
            reverse=True,
        )
        if not rows:
            raise ValueError()
        x = rows[0]
        date = x["periodEnd"]
        q = int(date[5:7]) // 3

        def fields(r):
            return dict(
                profit=scale(r["netIncome"], 10**8),
                core=scale(r.get("coreIncome"), 10**8),
                cash=scale(r["operatingCashFlow"], 10**8),
                revenue=scale(r["revenue"], 10**8),
            )

        self.b["finance"] = dict(
            **fields(x),
            notice=x["reportedDate"],
            periodEnd=date,
            revenueYoY=x.get("revenueYoY"),
            netIncomeYoY=x.get("netIncomeYoY"),
            roe=x.get("roe"),
        )
        self.context["财报"] = (
            f"{date} 年初累计，公告 {x['reportedDate']}，{x['source']}，{d['status']}，金额亿元"
        )
        if x.get("coreIncome") is not None:
            self.extra["F"] = {
                "扣非归母亿元": scale(x["coreIncome"], 10**8),
                "资产负债率百分数": x.get("debtRatio"),
            }
        prior = date[:4] + ("", "-03-31", "-06-30", "-09-30")[q - 1]
        if q == 1:
            self.extra["Q"] = {"前一季累计": dict(profit=0, cash=0, revenue=0, core=0)}
            self.context["单季"] = "一季度即本年首期累计"
        else:
            prev = next(
                (y for y in rows if y["periodEnd"] == prior and y["source"] == x["source"]), None
            )
            if prev:
                self.extra["Q"] = {"前一季累计": fields(prev)}
                self.context["单季"] = date + " 累计减 " + prior + " 累计"

    async def intel(self, topics):
        feeds = {}
        if "news" in topics:
            feeds.update(news=4, filings=4)
        if "flow" in topics or "M" in topics:
            feeds["daily"] = 8
        if "flow" in topics:
            feeds["intraday"] = 1

        async def read(kind, limit):
            try:
                cursor = None
                rows = []
                for _ in range(limit):
                    page = await self.stock(
                        "intelligence_page",
                        kind=kind,
                        limit=limit - len(rows),
                        **({"cursor": cursor} if cursor else {}),
                    )
                    if page["kind"] != kind:
                        raise ValueError("栏目错配")
                    rows.extend(page["rows"])
                    cursor = page.get("nextCursor")
                    if not cursor or len(rows) >= limit or not page["rows"]:
                        break
                self.sections[kind] = {**page, "rows": rows}
                if page.get("note"):
                    self.context[kind] = page["note"]
            except (TimeoutError, ValueError, LookupError, ArithmeticError, TypeError, OSError):
                self.context[kind] = "本栏目未取得，不能据此判断没有相关记录"
            self.done.add(kind)

        await asyncio.gather(*(read(k, n) for k, n in feeds.items() if k not in self.done))
        out = self.b["intelligence"]
        out["events"] = {}
        now = datetime.now(CN).timestamp() * 1000
        daily = {}
        latest = None
        for kind in sorted(self.sections):
            sec = self.sections[kind]
            items = [
                x
                for x in sec["rows"]
                if x.get("symbol") in (None, self.symbol)
                and x.get("at")
                and x["at"] <= now
                and (x.get("availableAt") or 0) <= now
            ]
            items.sort(key=lambda x: x["at"], reverse=True)
            if kind in ("news", "filings"):
                for x in items[:4]:
                    ev = out["events"]
                    ev[f"E{len(ev) + 1}"] = dict(
                        kind=kind,
                        title=x["title"][:160],
                        source=x.get("provider") or sec["source"],
                        published=local_time(x["at"])[: 10 if kind == "filings" else 19],
                        firstSeen=local_time(x["availableAt"])[:19]
                        if x.get("availableAt")
                        else "未知",
                        url=x.get("url"),
                    )
            elif kind == "daily":
                for x in items:
                    day = local_time(x["at"])[:10]
                    amt = scale(x.get("amount"), 10000)
                    if amt is not None and x["title"] == day:
                        daily.setdefault(day, amt)
                self.context["日资金"] = sec["source"]
            elif kind == "intraday" and items and local_time(items[0]["at"])[:10] == self.today:
                latest = items[0]
        series = sorted(daily.items())[-5:]
        if len(series) == 5:
            self.extra["M"] = {"近五个有数日净额万元": series}
            self.context["五日资金"] = series[0][0] + " 至 " + series[-1][0] + " 完整日口径"
        if daily:
            day, amt = series[-1]
            out.update(flowDate=day, mainNetWan=amt, basis=day + " 日主力净额")
        if latest and self.today not in daily:
            out.update(
                flowDate=self.today,
                mainNetWan=scale(latest.get("amount"), 10000),
                basis="新浪盘中估算主力净额 " + local_time(latest["at"])[:16],
            )
        if out.get("basis"):
            self.context["资金"] = out["basis"]

    async def runs(self):
        if not self.run_id:
            self.context["量化"] = "未选择运行，请指定运行编号"
            return
        key = dict(runId=self.run_id)
        d = await self.call("quant.read_run", key)
        if d.get("runId") != self.run_id or d.get("state") != "completed":
            raise ValueError()
        span_end = (d.get("tested") or {}).get("end") or d.get("resolvedUntil")
        if not isinstance(span_end, str):
            raise ValueError()
        end = datetime.fromisoformat(span_end[:10]).date().isoformat()
        if end > self.today:
            raise ValueError()
        kind = d.get("kind") or d.get("objectKind")
        if kind == "signal":
            kind = "factor"
        d["objectName"] = d.get("objectName") or d.get("name") or self.run_id
        table = {"strategy": "trades", "factor": "crossSection"}[kind]
        verified = dict(runId=self.run_id, state=d["state"], symbol=self.symbol)
        self.context["量化"] = (
            d["objectName"] + " " + self.run_id + " 已完成（completed），截止 " + end
        )
        if self.b["name"] == self.symbol:
            try:
                candidates = await self.call(
                    "market.instruments.search",
                    dict(query=self.symbol[:6], market="CN", assetClass="equity", limit=2),
                )
                for hit in candidates["results"]:
                    ins = hit["instrument"]
                    if hit["symbol"] == self.symbol == ins["symbol"] and ins.get("name"):
                        self.b["name"] = ins["name"]
                        break
            except (TimeoutError, ValueError, LookupError, TypeError, OSError):
                pass  # Display names are optional, the table match uses the exact symbol.

        async def read_table(**selector):
            rows = []
            cursor = None
            for _ in range(64):
                page = await self.call(
                    "quant.read_run_table",
                    dict(
                        **key,
                        table=table,
                        **selector,
                        limit=500,
                        **({"cursor": cursor} if cursor else {}),
                    ),
                )
                names = [col["name"] for col in page["columns"]]
                if "symbol" not in names and "instrument" in names:
                    names[names.index("instrument")] = "symbol"
                if page["rows"] and "symbol" not in names:
                    raise ValueError()
                rows.extend(dict(zip(names, v, strict=True)) for v in page["rows"])
                cursor = page.get("nextCursor")
                if not cursor:
                    break
            if (
                cursor
                or len(rows) != page["total"]
                or any(not x.get("symbol") and (kind == "strategy" or x.get("rank")) for x in rows)
            ):
                raise ValueError()
            if kind == "factor" and rows and "rank" not in rows[0]:
                if len({row["date"] for row in rows}) != 1 or len({row["symbol"] for row in rows}) != len(rows):
                    raise ValueError()
                scored = [row for row in rows if row.get("value") is not None]
                for i, row in enumerate(sorted(scored, key=lambda row: -Decimal(str(row["value"]))), 1):
                    row["rank"] = i
            matching = [x for x in rows if (x.get("symbol") or "").removeprefix("CN:") == self.symbol]
            return matching, rows

        async def section(day):
            if not d.get("objectKind"):
                return await read_table(date=day + "T23:59:59Z")
            # Native signal partitions are exact trading dates, including after weekends.
            for offset in range(8):
                date = (datetime.fromisoformat(day) - timedelta(days=offset)).date().isoformat()
                selected, rows = await read_table(date=date)
                if rows:
                    return selected, rows
            return [], []

        if kind == "factor":
            matching, rows = await section(end)
        else:
            matching, rows = await read_table()
        if kind == "strategy":
            closed = [x for x in matching if x["exit"] is not None]
            pnl = [Decimal(str(x["pnl"])) for x in closed]
            self.b["backtest"] = dict(
                **verified,
                strategy=d["objectName"],
                end=end,
                closed=len(pnl),
                wins=sum(n > 0 for n in pnl),
                pnlCNY=float(sum(pnl)) if pnl else None,
                unclosed=len(matching) - len(pnl),
                basis="仅选定运行该股，未见交易不代表持仓或曾入选",
            )
        elif len(matching) == 1 and matching[0].get("rank") is not None:
            row = matching[0]
            last = row["date"][:10]
            if last > end:
                raise ValueError()
            self.b["quant"] = dict(
                **verified,
                factor=d["objectName"],
                last=last,
                rank=row["rank"],
                universe=sum(z.get("rank") is not None for z in rows),
            )
            prev = (datetime.fromisoformat(last) - timedelta(days=1)).date().isoformat()
            prior, _ = await section(prev)
            if len(prior) == 1 and prior[0].get("rank") and prior[0]["date"][:10] < last:
                self.b["quant"].update(priorDate=prior[0]["date"][:10], priorRank=prior[0]["rank"])
