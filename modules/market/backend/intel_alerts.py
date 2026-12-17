"""V2.3. Best-effort context, with no writes to notification or signal state."""
import asyncio
import json
import logging
import math
import re
import time
from collections import deque
from datetime import timedelta, timezone
from pathlib import Path
from statistics import median
from urllib.parse import urlsplit

from vocabulary.intel_cards import cluster
from vocabulary.intel_events import TAPE, compact, date, group

from .monitor_references import References
from .monitor_smart import GRID, move

LOG = logging.getLogger(__name__)
CN = timezone(timedelta(hours=8))
H = 3600000
FEED_NAMES = {
    "news": "新浪财经",
    "search": "东财搜索",
    "filings": "巨潮资讯",
    "emAnn": "东财公告",
    "sinaLive": "新浪快讯",
    "liveCheck": "东财快讯",
    "wscn": "华尔街见闻",
}
TAGS = {
    "C39": "半导体|电子设备|通信设备|光模块|集成电路|芯片产业",
    "C35": "专用设备|工程机械|医疗器械",
    "C36": "汽车行业|汽车产业|整车|车企",
    "C38": "电气设备|储能|动力电池|新能源电池|光伏",
    "C27": "医药行业|制药|创新药|药品集采",
    "I65": "软件行业|软件板块|信息技术服务|软件产业",
    "C15": "白酒|酒企|酒业",
    "D44": "虚拟电厂|电力市场|发电企业|电力行业",
    "J66": "商业银行|银行业|银行板块",
    "J67": "证券行业|券商|证券公司",
    "J68": "保险业|险企|保险公司",
    "B09": "有色金属|黄金矿业",
    "B06": "煤炭行业|煤企",
    "B07": "油气开采",
    "K70": "房地产市场|房地产行业|房企",
    "I63": "通信运营商|电信行业",
    "C32": "有色金属",
    "Q84": "医疗服务",
    "E48": "基建行业",
    "A03": "生猪养殖",
}
LOW = {
    "基金持仓",
    "治理制度",
    "配套文件",
    "公司治理",
    "股本变动报表",
    "港股公告索引",
    "股东会",
    "市场综述",
    "行业盘点",
    "基金动态",
    "研报观点",
    "品牌活动",
    "回报方案",
    "其他公告",
    "未分类资讯",
    "行业会议",
    "业绩说明会",
    "互动答复",
    "宏观动态",
    "股东变动",
}
HIGH = {
    "业绩预告",
    "正式财报",
    "监管风险",
    "资产重组",
    "诉讼仲裁",
    "停复牌",
    "异常波动",
    "退市风险",
}
RULES = {
    "回购": "资本安排，不推断价格方向",
    "现金分红": "分派安排，不推断价格方向",
    "订单合同": "合同影响取决于执行和金额",
    "股东增持": "持股变化，需核对主体",
    "股东减持": "持股变化，需核对主体",
}


def search(p, s):
    return bool(re.search(p, s))


def grade(t, typ, stage, official):
    """No returns, volume, coverage count or signal direction enter this function."""
    if (
        typ in TAPE
        or typ in LOW
        or search(
            "研报|评级|建议|或将|传闻|盘点|资金流|融资融券|龙虎榜|异动解读|离职管理制度|工作细则|管理办法|股价|涨跌幅|涨停|跌停|量比|主力净|逼近|封板|涨超|跌超",
            t,
        )
    ):
        return "背景", "未判定", "行情复述、观点或依据不足"
    if stage in ("否认", "无逾期", "更正", "终止") or search(
        "未获|否认|不属实|传言|未中标|暂未|无逾期|不涉及|取消|澄清|暂无|终止|无意|没有|拟不|尚未|未收到|不超过.*意向",
        t,
    ):
        return "待核", "不确定", "否定、更正或事项变化需核原文"
    if search("分行|支行|分支|分公司|子公司|支公司|下属|旗下|孙公司", t):
        return "背景", "未判定", "涉及分支或关联主体，不能外推上市公司"
    grade = "高" if official and typ in HIGH else "中"
    if search(
        "传出|或获|或被|有望|可能|预计将|拟获|尚未|候选人|预中标|疑似|网传|预计获|未达|否决|若|不构成",
        t,
    ):
        return "待核", "不确定", "条件性或进度未定，需核实"
    if typ == "监管风险" and search(
        "责令改正|责令整改|收到.*警示函|立案调查|处罚决定书", t
    ):
        return grade, "偏负面", "监管措施涉及合规风险，未推算损失"
    if typ == "业务故障" and search("崩了|无法加载|宕机", t):
        return grade, "偏负面", "服务曾中断，当前恢复情况需另核实"
    if typ in ("产品进展", "临床研发") and search(
        "(?:药品|新药|化学药).{0,22}获批(?:注册)?上市|获得药品注册证书", t
    ):
        return grade, "偏正面", "药品准入取得进展，不代表销售已兑现"
    if (
        typ == "订单合同"
        and search("中标(?:通知书|金额)|项目中标|中标.{0,20}(?:万元|亿元)", t)
        and not search("流标|废标|风险|采购方|取消|中标公示|中标人公示", t)
    ):
        return grade, "偏正面", "中标线索，金额占比、签约和利润尚未核实"
    if typ in (
        "业绩预告",
        "业绩数据",
        "正式财报",
        "监管风险",
        "股东减持",
        "股东增持",
        "订单合同",
    ):
        pos = search(
            "扭亏|业绩预增|预计.*净利.*增长|净利(?:润)?同比(?:上升|增长)|预盈|获批量订单|(?:成功|确认)中标",
            t,
        )
        neg = search(
            "预亏|预减|首亏|净利(?:润)?同比(?:下滑|下降|减少)|被立案|收到.*处罚决定书|被罚款|退市风险警示",
            t,
        )
        if (
            official
            and typ in ("股东增持", "股东减持")
            and stage in ("进展", "完成")
            and not search("增持.*减持|减持.*增持", t)
        ):
            pos, neg = typ == "股东增持", typ == "股东减持"
        if pos != neg and not search(
            "由盈转亏.*扭亏|预增.*扣非.*降|预计.*可能|或将|同比.*环比|分析师|券商|有望",
            t,
        ):
            return (
                grade,
                "偏正面" if pos else "偏负面",
                "标题存在明确经营、持股或风险表述，待核原文",
            )
    return grade, "不确定", RULES.get(typ, "只识别事项性质，不推断涨跌")


def event_item(g, now, names):
    first = g["items"][0]
    records = [r for x in g["items"] for r in x["evidence"]]
    for r in records:
        assert (
            max(r["published"],r["available"],r["firstSeen"]) <= now and r["subject"] == first["subject"] and r["direct"]
        )
    oldest = min(r["published"] for r in records)
    typ = first["info"]["type"]
    stage = first["info"]["stage"]
    official = first["kind"] == "公告"
    rank, tilt, reason = grade(compact(first["title"]), typ, stage, official)
    name = compact(names[first["subject"]])
    text = compact(first["title"])
    if not official:
        extra = any(
            compact(n) in text for c, n in names.items() if c != first["subject"]
        )
        if (
            extra
            or name not in text
            or (
                typ == "订单合同"
                and "中标" in text
                and (
                    text.index("中标") < text.index(name)
                    or not search(
                        re.escape(name)
                        + r"(?:\(\d{6}(?:\.[a-z]+)?\))?:?(?:成功|确认)?中标",
                        text,
                    )
                )
            )
        ):
            rank, tilt, reason = "背景", "未判定", "多主体或主体角色不明确"
    if not official and (
        search("已恢复正常|已恢复服务|日前|昨日|上周|前日|回顾|复盘", text)
        or (date(now)[-5:] >= "13:00" and search("早盘|今早|上午", text))
    ):
        rank, tilt, reason = (
            "背景",
            "未判定",
            "回顾较早事项或已恢复，报道时间不等于发生时间",
        )
    age = now - oldest
    if age > 24 * H:
        rank, tilt, reason = "背景", "未判定", "超过 24 小时，仅供回顾"
    return dict(
        title=first["title"],
        kind=first["kind"],
        typ=typ,
        stage=stage,
        rank=rank,
        tilt=tilt,
        reason=reason,
        relation="公司披露" if official else "标题点名",
        published=oldest,
        age=age // 60000,
        sources=[
            dict(
                source=FEED_NAMES[r["feed"]],
                pub=r["published"],
                seen=r["firstSeen"],
                available=r["available"],
                url=r["payload"].get("url") or r["payload"]["row"].get("url"),
                title=r["payload"]["title"],
            )
            for r in records
        ],
    )


def sort_items(items):
    return sorted(
        items,
        key=lambda x: (
            x["rank"] not in ("高", "中"),
            x["age"] >= 60,
            {"高": 0, "中": 1, "待核": 2, "背景": 3}[x["rank"]],
            x["kind"] != "公告",
            x["age"],
        ),
    )


def response(c, industry, changes, peers):
    value = changes.get(c)
    if value is None:
        return {}
    out = {"change": value}
    sample = [
        d for k, d in changes.items() if k != c and d is not None and math.isfinite(d)
    ]
    if len(sample) >= 20:
        out["market"] = round(median(sample), 3)
    values = [
        changes[k]
        for k in peers
        if k != c and changes.get(k) is not None and math.isfinite(changes[k])
    ]
    if industry and len(values) >= 3:
        m = median(values)
        ratio = sum(x * value > 0 for x in values) / len(values)
        out.update(
            peers=len(values),
            mid=round(m, 3),
            excess=round(value - m, 3),
            same=round(ratio * 100),
            sync=bool(value * m > 0 and abs(m) >= 0.2 and ratio >= 2 / 3),
        )
    return out


def safe_link(url):
    return url if url and urlsplit(url).scheme in ("http","https") and urlsplit(url).hostname else None


def money(view, code):
    # Most recent *observed* interval, never use a later download or cross lunch.
    points = {}
    for row in view.records(code, ["intraday"], since=view.t-600001):
        body = row["payload"]["row"]
        points[row["published"]] = (float(body["amount"]), body.get("provider","东方财富"))
    for end in sorted(points, reverse=True):
        start = end-300000
        if end>view.t or view.t-end>300000 or start not in points:
            continue
        label = date(end)[-5:]
        if not ("09:36"<=label<="11:30" or "13:06"<=label<="15:00"):
            continue
        a, b = points[start], points[end]
        if a[1]==b[1] and math.isfinite(b[0]-a[0]):
            return f'{date(start)[-5:]}–{label} 主力净额 {(b[0]-a[0])/10000:+,.2f} 万元 · {b[1]}'
    return None


def signed_change(value):
    return "0.00" if abs(value)<0.005 else f"{value:+.2f}"


def describe(hub, code, now, names, changes, industries):
    industry = industries.get(code,"")
    resp = response(code,industry,changes,[k for k,v in industries.items() if v==industry])
    lines, clues, articles, missing = [], [], [], []
    if resp:
        lines.append(f'近 5 分钟 {signed_change(resp["change"])}%'+
                     (f' · 其余盯盘股中位数 {signed_change(resp["market"])}%' if "market" in resp else ""))
    if "mid" in resp:
        lines.append(f'Baostock {industry} · 另 {resp["peers"]} 股中位数 {signed_change(resp["mid"])}% · 相差 {signed_change(resp["excess"])} 个百分点 · 同向 {resp["same"]}% · '+
                     ("板块共振" if resp["sync"] else "未达共振条件"))
    else:
        lines.append((industry+" · " if industry else "")+"同业或同期行情不足，暂不判断板块联动")
    try:
        with hub.view(now) as view:
            for feed in ("news","search","filings","emAnn"):
                try:
                    if view.status(code,feed,900000)["stale"]:
                        missing.append(FEED_NAMES[feed])
                    for r in view.records(code,[feed],since=now-48*H-1):
                        if r["published"]<=now and r["kind"] in ("公告","新闻"):
                            r["name"]=names[code]
                            articles.append(r)
                except Exception:
                    missing.append(FEED_NAMES[feed])
            try:
                flow = money(view,code)
            except Exception:
                flow = None
            lines.append(flow or "缺少同期同口径资金数据")
            tags = TAGS.get(industry[:3])
            for feed, span, source in (("policy",14*24*H,"政策"), ("headlines",24*H,"市场快讯")):
                if not tags:
                    break
                try:
                    rows=(view.board(feed) or {}).get("payload",{}).get("row",[])
                    for r in rows:
                        if not (0<=now-r["at"]<=span and (r.get("availableAt") or 0)<=now):
                            continue
                        if re.search(tags,r["title"]) and compact(names[code]) not in compact(r["title"]):
                            clues.append(dict(title=r["title"][:180],label=f'行业背景 · {source} · {date(r["at"])}',
                                              reason="行业关键词匹配，适用性待核实",url=safe_link(r.get("url"))))
                            break
                except Exception:
                    missing.append(source)
                    LOG.debug("Optional sector feed unavailable: %s", feed, exc_info=True)
    except Exception:
        missing.append("信息差")
    items=[]
    try:
        for g in group(cluster(articles)):
            items.append(event_item(g,now,names))
    except Exception:
        missing.append("标题解析")
    items=sort_items(items)
    recent=[x for x in items if x["rank"] in ("高","中") and x["age"]<60]
    conflict=len({x["tilt"] for x in recent if x["tilt"] in ("偏正面","偏负面")})>1
    verdict=("近一小时线索方向不一，需核原文" if conflict else
             "近一小时有个股线索，因果未确认" if recent else
             "仅有较早个股线索，不作即时归因" if any(x["rank"] in ("高","中") for x in items) else
             "部分信息不可用，暂不能解释" if missing else "暂无明确个股线索")
    if missing:
        lines.append("未收录、过期或不完整 · "+"、".join(dict.fromkeys(missing)))
    chosen=items[:3]
    if conflict:
        chosen=[next(x for x in recent if x["tilt"]==side) for side in ("偏正面","偏负面")]
    for x in reversed(chosen):
        src=x["sources"][0]
        clues.insert(0,dict(title=x["title"][:180],reason=x["reason"],url=safe_link(src["url"]),
            label=f'{x["kind"]} · {x["typ"]} · 关注度 {x["rank"]} · {x["tilt"]} · {src["source"]} · 发布 {date(src["pub"])} · 收录 {date(src["seen"])}'))
    return dict(verdict=verdict,lines=lines,clues=clues)


class Explanations:
    def __init__(self,market):
        self.market=market
        self.info=market.intelligence
        self.pending=deque()
        self.cache={}
        self.worker=None
        self.warm=None
        self.industries={}
        self.seen=0
        self.next_industry=0
        self.due={}
        self.refs=References(market)

    def load_industry(self,now):
        for path in (self.info.path.with_name("monitor-industries.json"),Path(__file__).with_name("industry_reference.json")):
            try:
                data=json.loads(path.read_text(encoding="utf8"))
                if 0<=now-data["seen"]<14*24*H and data["seen"]>self.seen and isinstance(data["table"],dict):
                    return data
            except Exception:
                continue
        return None

    def stop(self):
        if self.warm:
            self.warm.cancel()
        self.due.clear()
        self.pending.clear()
        self.refs.stop()

    def schedule(self,now,valid):
        if self.warm and not self.warm.done():
            return
        jobs=[("market","headlines",300),("market","policy",900)]
        jobs.extend((c,k,60 if k=="intraday" else 300)
                    for c in sorted(valid) for k in ("news","filings","intraday","search","emAnn"))
        jobs.sort(key=lambda job:self.due.get(job[:2],0))
        self.due={k:v for k,v in self.due.items() if k[0] in valid or k[0]=="market"}
        jobs=[j for j in jobs if self.due.get(j[:2],0)<=now]
        if jobs or now>=self.next_industry:
            self.warm=self.market.track_task(asyncio.create_task(self.refresh(now,jobs)))

    async def refresh(self,now,jobs):
        async def classifications():
            if now<self.next_industry:
                return
            self.next_industry=now+1800000
            try:
                reg=self.market.registry
                if not reg.enabled("baostock"):
                    self.industries={}
                    return
                if not self.industries:
                    data=await asyncio.to_thread(self.load_industry,now)
                    if data:
                        self.industries=data["table"]
                        self.seen=data["seen"]
                if self.industries and 0<=now-self.seen<20*H:
                    self.next_industry=self.seen+20*H
                    return
                client=reg.entry("baostock").source.client
                _, rows=await asyncio.wait_for(client.query("query_stock_industry","",""),75)
                seen=time.time_ns()//1000000
                today=date(seen)[:10]
                table={}
                for updated,stock,_,industry,*_ in rows:
                    if industry and updated and updated<today and re.fullmatch(r"(sh|sz)\.\d{6}",stock):
                        table[stock[3:]+"."+stock[:2].upper()]=industry
                if len(table)>1000:
                    self.industries=table
                    self.seen=seen
                    self.next_industry=now+8*H
                    path=self.info.path.with_name("monitor-industries.json")
                    def save():
                        tmp=path.with_suffix(".part")
                        tmp.write_text(json.dumps(dict(seen=seen,table=table),ensure_ascii=False),encoding="utf8")
                        tmp.replace(path)
                    await asyncio.to_thread(save)
            except Exception:
                LOG.debug("Optional classification unavailable",exc_info=True)
        async def collect():
            for c,k,ttl in jobs:
                self.due[c,k]=time.time_ns()//1000000 + ttl*1000
                try:
                    await asyncio.wait_for(self.info._refresh(c,k),14)
                except Exception:
                    LOG.debug("Optional feed unavailable",exc_info=True)
                await asyncio.sleep(.35)
        await asyncio.gather(classifications(),collect())

    def context(self,t,names,lanes):
        i=GRID.index(date(t)[-5:])
        changes={}
        if i>=5 and not 120<=i<125:
            for c,lane in lanes.items():
                if c in names and lane.last>=i and lane.stream:
                    changes[c]=move(lane.stream.base.rows,i,5)
        sectors={c:self.industries[c] for c in names if c in self.industries and 0<=t-self.seen<14*24*H}
        return changes,sectors

    def prime(self,t,code,stocks):
        if self.refs.minute==t:
            return
        held={c for c,s in stocks.items() if s.get("enabled")}
        ind=self.industries.get(code) if 0<=t-self.seen<14*24*H else None
        if ind and sum(self.industries.get(k)==ind for k in held if k!=code)>=3:
            ind=None
        self.refs.prime(t,held,ind,self.industries)

    def highlights(self,t,codes,lanes,stocks,early):
        names={c for c,s in stocks.items() if s.get("enabled")}
        changes,sectors=self.context(t,names,lanes)
        results={}
        for c in codes:
            if c not in changes:
                continue
            ind=sectors.get(c)
            ref=self.refs.preview(t,c,ind) if early else self.refs.samples.get((c,t),{})
            x=changes[c]
            fields={}
            index=ref.get("index")
            if index is not None:
                gap=x-index
                relative=("持平" if abs(gap)<0.005 else
                          f'{"跑赢" if gap>0 else "跑输"} {abs(gap):.2f} 个百分点')
                fields["index"]=f"沪深300 {signed_change(index)}%，{relative}"
            local={k:v for k,v in changes.items() if k!=c and ind and sectors.get(k)==ind}
            if len(local)<3:
                local.update(ref.get("peers",{}))
            r=response(c,ind,{c:x,**local},local)
            if "mid" in r:
                fields["peers"]=f'同业{r["peers"]}股中位 {signed_change(r["mid"])}%'+("，板块共振" if r["sync"] else "")
            if fields:
                results[c]=(signed_change(x)+"%",fields)
        return results

    def offer(self,events,lanes,stocks):
        names={c:s["name"] for c,s in stocks.items() if s.get("enabled")}
        contexts={}
        for e in sorted(events,key=lambda e:-e["level"]):
            if len(self.pending)>=256:
                break
            t=e["time"]
            if t not in contexts:
                changes,sectors=self.context(t,names,lanes)
                contexts[t]=(changes,sectors)
            self.pending.append((e["symbol"],t,names,*contexts[t]))
        if not self.worker or self.worker.done():
            self.worker=self.market.track_task(asyncio.create_task(self.drain()))
        jobs={}
        for t,(changes,sectors) in contexts.items():
            codes=[e["symbol"] for e in events if e["time"]==t]
            jobs[t]=self.refs.submit(t,codes,changes,sectors,names,self.industries)
        return jobs

    async def drain(self):
        while self.pending:
            args=self.pending.popleft()
            key=args[:2]
            if key in self.cache:
                continue
            try:
                detail=await asyncio.to_thread(describe,self.info.hub,*args)
                if getattr(self.info,"fuyao",None) is not None:
                    from .fuyao import safe, stamp, SOURCE
                    rows=safe(self.info,key[0],key[1],"stock")
                    if rows:
                        detail["lines"].append(SOURCE+" · 以下为同期背景，不能确认因果")
                        for row in rows:
                            detail["lines"].append(stamp(row['at']).strftime("%H:%M:%S")+" · "+row["title"][:128])
                if len(self.cache)>=500:
                    self.cache.pop(next(iter(self.cache)))
                self.cache[key]=(detail,args[3].get(key[0]))
            except Exception:
                LOG.debug("Alert enrichment skipped",exc_info=True)

    def comparison(self,key,detail,value):
        if value is None:
            return detail
        ref=self.refs.samples.get(key,{})
        lines=list(detail["lines"])
        index=ref.get("index")
        if index is not None:
            lines[0]+=f" · 沪深 300 {signed_change(index)}% · 相差 {signed_change(value-index)} 个百分点（腾讯同期分钟线）"
        else:
            lines[0]+=" · 沪深 300 暂无同期数据"
        peers=ref.get("peers",{})
        if len(peers)>=3:
            code=key[0]
            r=response(code,ref["industry"],{code:value,**peers},peers)
            lines[1]=(f'Baostock {ref["industry"]} · 另 {r["peers"]} 股中位数 {signed_change(r["mid"])}% · '
                      f'相差 {signed_change(r["excess"])} 个百分点 · 同向 {r["same"]}% · '+
                      ("板块共振" if r["sync"] else "未达共振条件"))
            lines.insert(2,"自动补充同业样本（腾讯同期分钟线） · "+"、".join(ref["extra"]))
        return dict(detail,lines=lines)

    def decorate(self,events):
        result=[]
        for e in events:
            key=e["symbol"],e["time"]
            entry=self.cache.get(key) if "level" in e else None
            detail=self.comparison(key,*entry) if entry else None
            result.append(dict(e,explanation=detail) if detail else e)
        return result
