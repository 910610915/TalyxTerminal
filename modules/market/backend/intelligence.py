"""Public A-share feeds. Snapshots are shared across workspaces and versioned at observation."""
from __future__ import annotations

import asyncio
import html
import json
import re
import sqlite3
from contextlib import closing, nullcontext
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

from talyx_sdk import ContractError

from vocabulary.quality import visible_at

CN = timezone(timedelta(hours=8))
BOARD = ("sectors", "hot", "trends", "headlines", "buyers","policy")
INCREASE_FEEDS = ("holder_purchases", "insider_purchases")
FUND_BOARD = ("buyers", "financing", "buybacks", "increases", *INCREASE_FEEDS)
STOCK = ("news", "filings", "intraday", "daily")
SOURCES = {"holder_purchases": "东方财富 · 重要股东", "insider_purchases": "东方财富 · 董监高及相关人员",
           "financing": "东方财富 · 融资融券明细", "buybacks": "巨潮资讯", "increases": "巨潮资讯",
           "sectors": "东方财富", "buyers": "东方财富", "hot": "同花顺热榜",
           "trends": "百度热搜 · 财经相关", "headlines": "新浪财经滚动", "news": "新浪财经个股关联", "filings": "巨潮资讯",
           "intraday": "东方财富", "daily": "东方财富"}
STOCK_RE = re.compile(r"^\d{6}\.(SZ|SH|BJ)$")
FLOWS = ("intraday", "daily")
SINA_FLOW = "https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/MoneyFlow."
A_SHARE = re.compile(r"^(sh(?:60|68)|sz(?:00|30)|bj(?:4|8|92))\d+$")


def clock(text):
    return int(datetime.fromisoformat(text).replace(tzinfo=CN).timestamp() * 1000)


def web_link(url):
    return url if urlparse(url).scheme in {"https", "http"} else None


def code_of(number):
    return f"{number}.{'SH' if number[0] in '569' and not number.startswith('92') else 'BJ' if number[0] in '489' else 'SZ'}"


def item(title, **fields):
    return {"title": str(title), **{k: v for k, v in fields.items() if v is not None}}


from vocabulary.intel_cards import cards, headline_key, normalize

from .intel_documents import NDRC, Documents, policies
from .intel_hub import Hub, Record, encode, fingerprint
from .intel_hub import clock as now_ms
from .intel_shared import Page, Shared

SOURCES.update(policy="国家发展改革委",search="东方财富新闻",emAnn="东方财富公告")
ALIAS={"search":"news","emAnn":"filings"}
DOCS=("news","filings")
GROUPS={"news":("news","search"),"filings":("filings","emAnn")}


class Intelligence:
    def __init__(self, root, egress, *, fuyao=None):
        self.fuyao=fuyao
        self.path = root / "market-intelligence.sqlite"
        self.egress = egress
        self.locks = {}
        self.stock_gate = asyncio.Semaphore(3)
        self.orgs = {}
        self.names = {}
        with closing(sqlite3.connect(self.path, timeout=15)) as db, db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS snapshots(
                    scope TEXT, feed TEXT, observed INTEGER, data TEXT,
                    PRIMARY KEY(scope,feed,observed));
                CREATE TABLE IF NOT EXISTS refreshed(
                    scope TEXT, feed TEXT, checked INTEGER, PRIMARY KEY(scope,feed));
                CREATE TABLE IF NOT EXISTS versions(
                    scope TEXT, feed TEXT, id TEXT, known INTEGER, payload TEXT,
                    PRIMARY KEY(scope,feed,id,known));
                CREATE INDEX IF NOT EXISTS versions_time ON versions(scope,feed,known);
                CREATE TABLE IF NOT EXISTS quality_seen(
                    scope TEXT, feed TEXT, id TEXT, known INTEGER, seen INTEGER NOT NULL,
                    PRIMARY KEY(scope,feed,id,known));
            """)

            # Legacy disclosures have a publication clock but no observation clock.
            # Use retained matching snapshots, never assign their historical publication date.
            if db.execute("SELECT 1 FROM versions LIMIT 1").fetchone() and not db.execute(
                    "SELECT 1 FROM quality_seen LIMIT 1").fetchone():
                proof = {}
                for scope, feed, stamp, raw in db.execute("SELECT scope,feed,observed,data FROM snapshots"):
                    feed = feed.split("@")[0]
                    if feed not in STOCK:
                        continue
                    for row in json.loads(raw):
                        key = (scope, feed, json.dumps(row, sort_keys=True))
                        proof[key] = min(stamp, proof.get(key, stamp))
                for scope, feed, key, known, raw in db.execute("SELECT scope,feed,id,known,payload FROM versions"):
                    row = json.loads(raw)
                    stamp = known if feed in FLOWS else proof.get((scope, feed, json.dumps(row, sort_keys=True)))
                    if stamp is not None:
                        seen = visible_at(row, max(known, stamp), require_date=True)
                        if seen is not None:
                            db.execute("INSERT OR IGNORE INTO quality_seen VALUES (?,?,?,?,?)",
                                       (scope, feed, key, known, seen))

        self.hub = Hub(self.path,self._project)
        self.shared = Shared(self.hub,limit=6)
        self.documents = Documents(self)

    def cached(self, scope, feed, cutoff, *, db=None):
        with (nullcontext(db) if db is not None else closing(sqlite3.connect(self.path, timeout=15))) as db:
            row = db.execute("SELECT observed,data FROM snapshots WHERE scope=? AND feed=? AND observed<=? "
                             "ORDER BY observed DESC LIMIT 1", (scope,feed,cutoff)).fetchone()
            check = db.execute("SELECT checked FROM refreshed WHERE scope=? AND feed=?", (scope,feed)).fetchone()
        return (row[0],json.loads(row[1]),check[0] if check else row[0]) if row else (None,[],0)

    def save(self, scope, feed, stamp, rows, archive_key=None):
        if rows:
            with closing(sqlite3.connect(self.path,timeout=15)) as db, db:
                self._save(db,scope,feed,stamp,rows,archive_key)

    def _save(self,db,scope,feed,stamp,rows,archive_key=None,*,live=False):
        snapshot_key = archive_key or feed
        payload = json.dumps(rows, ensure_ascii=False, separators=(",", ":"))
        previous = db.execute("SELECT data FROM snapshots WHERE scope=? AND feed=? ORDER BY observed DESC LIMIT 1",
                              (scope,snapshot_key)).fetchone()
        if not previous or previous[0] != payload:
            db.execute("INSERT OR REPLACE INTO snapshots VALUES (?,?,?,?)", (scope,snapshot_key,stamp,payload))
            if feed in STOCK:
                db.execute("DELETE FROM snapshots WHERE scope=? AND feed=? AND observed<?", (scope,snapshot_key,stamp))
                for row in rows:
                    seen = visible_at(row, stamp, require_date=True)
                    if seen is None:
                        continue
                    key = row.get("url") or row["title"]
                    encoded = json.dumps(row, ensure_ascii=False)
                    old = db.execute("SELECT payload,known FROM versions WHERE scope=? AND feed=? AND id=? "
                                     "ORDER BY known DESC LIMIT 1", (scope,feed,key)).fetchone()
                    if old and "摘录证据" in old[0]:
                        prior=json.loads(old[0])
                        prior["detail"]=prior["detail"].split("\n摘录证据\n")[0]
                        if prior==row:continue
                    if not old or old[0] != encoded:
                        # Dated disclosures/headlines can be backfilled. Corrections and retrospective
                        # vendor flow classifications are only usable once actually observed.
                        known = stamp if live or old or feed in FLOWS else min(stamp, row.get("availableAt",row["at"]))
                        db.execute("INSERT OR REPLACE INTO versions VALUES (?,?,?,?,?)",
                                   (scope,feed,key,known,encoded))
                    else:
                        known = old[1]
                    db.execute("INSERT OR IGNORE INTO quality_seen VALUES (?,?,?,?,?)",
                               (scope,feed,key,known,seen))
        db.execute("INSERT OR REPLACE INTO refreshed VALUES (?,?,?)",(scope,snapshot_key,stamp))

    def archive(self, symbols, cursor, through):
        with closing(sqlite3.connect(self.path, timeout=15)) as db:
            if through is None:
                through = db.execute("SELECT coalesce(max(rowid),0) FROM versions").fetchone()[0]
            batch = db.execute("SELECT v.rowid,v.scope,v.feed,v.id,q.seen,v.payload FROM versions v JOIN quality_seen q USING(scope,feed,id,known) "
                               "WHERE v.rowid>? AND v.rowid<=? AND v.scope IN (SELECT value FROM json_each(?)) "
                               "ORDER BY v.rowid LIMIT 501", (cursor, through, json.dumps(symbols))).fetchall()
        return {"through": through, "nextCursor": batch[499][0] if len(batch)>500 else None,
                "rows": [{"symbol": s, "kind": f, "key": key, "availableAt": known, "row": json.loads(raw)}
                         for _,s,f,key,known,raw in batch[:500]]}

    def history(self, scope, feed, cutoff, *, observed=False, db=None):
        if feed in BOARD or feed in FUND_BOARD:
            observed, rows, _ = self.cached(scope,feed,cutoff,db=db)
            return observed, rows
        with (nullcontext(db) if db is not None else closing(sqlite3.connect(self.path, timeout=15))) as db:
            source = ("SELECT v.scope,v.feed,v.id,v.known,q.seen AS stamp,v.payload FROM versions v "
                      "JOIN quality_seen q USING(scope,feed,id,known)" if observed else
                      "SELECT scope,feed,id,known,known AS stamp,payload FROM versions")
            rows = db.execute("SELECT stamp,payload FROM (SELECT stamp,payload,"
                              "row_number() OVER(PARTITION BY id ORDER BY stamp DESC,known DESC) AS pos "
                              "FROM (" + source + ") WHERE scope=? AND feed=? AND stamp<=?) WHERE pos=1 "
                              "ORDER BY json_extract(payload,'$.at') DESC LIMIT ?",
                              (scope,feed,cutoff,240 if feed=='intraday' else 120)).fetchall()
        values = [dict(json.loads(p),availableAt=k) for k,p in rows]
        if feed in FLOWS and values:
            # Different vendors classify orders differently. Keep a series on one convention.
            provider = values[0].get("provider", "东方财富")
            values = [v for v in values if v.get("provider", "东方财富") == provider]
        if feed == "intraday" and values:
            values = [v for v in values if v["title"][:10] == values[0]["title"][:10]]
        return max((v["availableAt"] for v in values),default=None), values

    async def read(self, symbol=None, as_of=None, *, market_funds=False, stock_feed=None):
        scope = symbol.upper() if symbol else "market"
        if symbol and not STOCK_RE.fullmatch(scope):
            raise ContractError("invalid_input","请使用带交易所后缀的 A 股代码，如 000425.SZ")
        cutoff = None
        if as_of:
            when = datetime.fromisoformat(as_of.replace("Z","+00:00"))
            if not when.tzinfo:
                raise ContractError("invalid_input","历史查询必须指定带时区的时刻")
            cutoff = int(when.timestamp()*1000)
        feeds = STOCK if symbol else FUND_BOARD if market_funds else BOARD
        if symbol and market_funds:
            feeds = (*STOCK, *INCREASE_FEEDS)
        job=None
        if cutoff is None and not market_funds and stock_feed in (None,"market_context") and hasattr(self.fuyao,"kick"):
            job=self.fuyao.kick([scope]) if symbol else self.fuyao.kick()
        if stock_feed=="market_context" and symbol and not market_funds:
            if job:await self.fuyao.ready(job)
            from .fuyao import safe, SOURCE
            t=now_ms() if cutoff is None else cutoff
            if t>now_ms():
                raise ContractError("invalid_input","历史查询不能晚于当前时间")
            rows=safe(self,scope,t,"stock")
            return dict(symbol=symbol,asOf=as_of,sections=[dict(kind=stock_feed,source=SOURCE,rows=rows,
                asAt=max((r["at"] for r in rows),default=None),
                note=("成分数据未齐，板块关联可能不完整" if hasattr(self.fuyao,"coverage") and (not self.fuyao.index_ids or self.fuyao.coverage()[0]<len(self.fuyao.index_ids) or self.fuyao.failed)
                      else None if rows else "当前快照无匹配，不能判断未发生异动"))])
        if stock_feed is not None:
            if not symbol or market_funds or stock_feed not in STOCK:
                raise ContractError("invalid_input", "无效的个股栏目")
            feeds = (stock_feed,)
        issues={}
        if cutoff is None:
            sources=[s for f in feeds for s in GROUPS.get(f,(f,))]
            results=await asyncio.gather(*(self._refresh(scope,s) for s in sources))
            issues=dict(zip(sources,results))
            if self.egress is not None and not (scope=="market" and market_funds) and stock_feed not in FLOWS:
                try:
                    await self.documents.enrich(scope)
                except Exception:
                    import logging
                    logging.getLogger(__name__).warning("Supplementary evidence unavailable for %s",scope,exc_info=True)
        elif cutoff>now_ms():
            raise ContractError("invalid_input","历史查询不能晚于当前时间")
        sections=await asyncio.to_thread(self._result,scope,feeds,cutoff if cutoff is not None else now_ms(),issues,cutoff is not None)
        if job:await self.fuyao.ready(job)
        if stock_feed is None and (symbol or not market_funds) and self.fuyao is not None:
            from .fuyao import safe
            extra=safe(self,scope if symbol else None,cutoff if cutoff is not None else now_ms(),"sections")
            if not symbol and cutoff is None and getattr(self.fuyao,"enabled",None):
                if hasattr(self.fuyao,"coverage"):
                    have,total=self.fuyao.coverage()
                    for sec in extra:
                        if sec["kind"]=="fy_indices":
                            sec["note"]=f"成分名单 {have}/{total} · 盘中全量约 4 分钟，重点板块约 1 分钟"
                    if have<total and self.fuyao.loader and not self.fuyao.loader.done():
                        extra.append(dict(kind="fy_status",source="同花顺金融数据 API",rows=[],asAt=None,note=f"板块成分同步中 {have}/{total}，个股关联暂不完整。"))
                if not extra or self.fuyao.failed:
                    extra.append(dict(kind="fy_status",source="同花顺金融数据 API",rows=[],asAt=None,note="扶摇部分数据暂缺，稍后自动重试。"))
            sections.extend(extra)
        return dict(symbol=symbol,asOf=as_of,sections=sections)

    def _project(self, db, scope, source, stamp, records):
        feed = ALIAS.get(source, source)
        rows = [r.data["row"] for r in records] if feed in STOCK else records[0].data["row"]
        self._save(db, scope, feed, stamp, rows, source, live=True)

    async def _page(self, scope, source):
        if source in ALIAS:
            raw = await self.secondary(scope, source)
        else:
            raw = await self.fetch(scope, source)
        if not isinstance(raw,list):
            raise ValueError("invalid response")
        feed=ALIAS.get(source,source)
        records={}
        dropped=0
        if source=="news" and not self.names.get(scope) and self.egress:
            try:
                await self.company(scope)
            except (ContractError,ValueError,OSError,TimeoutError):
                pass
        name=self.names.get(scope,"")
        for a in raw:
            try:
                r=dict(a)
                title=r["title"].strip()
                if not title:
                    raise ValueError("empty title")
                if feed not in STOCK:
                    continue
                at=r["at"]
                release=visible_at(r,0,require_date=True)
                if release is None or at<946684800000 or at>now_ms()+86400000:
                    raise ValueError("invalid timestamp")
                direct=True
                if feed in DOCS:
                    kind="新闻" if feed=="news" else "公告"
                    if kind=="公告" and name:
                        title=re.sub(r"^"+re.escape(name)+r"\s*[:：]\s*","",title).strip() or title
                    if kind=="新闻":
                        direct=bool((name and normalize(name) in normalize(title)) or
                                    re.search(r"(?<!\d)"+scope[:6]+r"(?!\d)",title))
                    r.update(provider=SOURCES[source],title=title,detail=SOURCES[source] if direct else "相关报道 · "+SOURCES[source])
                    if name:r["detail"]+="\n主体 · "+" ".join(name.split())
                    key=r["url"]
                    data=dict(title=title,url=key,titleKey=headline_key(title,name,kind),row=r)
                else:
                    key=title
                    kind="minute" if feed=="intraday" else "daily"
                    if kind=="minute" and title.endswith("09:35") and not any(
                            x["title"]==title[:10]+" 09:30" for x in raw):
                        r.pop("five",None)
                    data=dict(amount=r["amount"],row=r)
                rec=Record(key,kind,at,release,data,direct)
                rec.check()
                encode(data)
            except (TypeError,ValueError,KeyError,AttributeError,OverflowError):
                dropped+=1
                continue
            if key in records and records[key]!=rec:
                raise ValueError("conflicting versions")
            records[key]=rec
        if feed not in STOCK and raw:
            if not all(isinstance(x,dict) and isinstance(x.get("title"),str) and x["title"].strip() for x in raw):
                raise ValueError("invalid board")
            # A board without publication times can reuse its last identical revision.
            stamp=now_ms()
            prior,rows,_=await asyncio.to_thread(self.cached,scope,source,stamp)
            if prior and rows==raw:
                stamp=prior
            records["snapshot"]=Record("snapshot","board",stamp,stamp,dict(row=raw))
        return Page(list(records.values()),[dict(source=SOURCES[source],digest=fingerprint(raw))],
                    partial=f"已忽略 {dropped} 条异常数据" if dropped and records else "")

    async def _refresh(self,scope,source):
        ttl=300000 if source in ("news","search","filings","emAnn","daily","headlines","hot") else 60000
        if source in {"policy","financing","buybacks","increases"}:
            ttl=900000
        try:
            state=await self.shared.refresh(scope,source,self._page,ttl=ttl,retry=60000)
            if state["status"]=="ok":
                return None
            if state["status"]=="partial":
                return SOURCES[source]+" "+state["note"]
            return SOURCES[source]+(" 未返回记录" if state["status"]=="empty" else " 暂不可用")
        except (sqlite3.Error,OSError,ValueError):
            return SOURCES[source]+" 暂不可用"

    def _result(self,scope,feeds,cutoff,issues,historical):
        sections=[]
        with closing(sqlite3.connect(self.path,timeout=15)) as db:
            db.execute("BEGIN")
            for feed in feeds:
                sources=GROUPS.get(feed,(feed,))
                note="；".join(issues[s] for s in sources if issues.get(s)) or None
                if historical or feed in DOCS:
                    stamp,rows=self.history(scope,feed,cutoff,observed=True,db=db)
                    if feed in DOCS:
                        rows=cards(scope,feed,rows)
                        if not historical:
                            refreshed=db.execute("SELECT max(checked) FROM refreshed WHERE scope=? AND feed IN (?,?) AND checked<=?",
                                (scope,*sources,cutoff)).fetchone()[0]
                            stamp=refreshed or stamp
                else:
                    stamp,rows,checked=self.cached(scope,feed,cutoff,db=db)
                    if checked and checked<=cutoff:
                        stamp=checked
                kept=[]
                for row in rows:
                    if feed in INCREASE_FEEDS and scope!="market" and row.get("symbol")!=scope:
                        note="已忽略与当前股票不匹配的增持明细"
                        continue
                    first=visible_at(row,stamp if stamp is not None else cutoff,require_date=feed in STOCK)
                    if first is not None and first<=cutoff:
                        kept.append(self.documents.policy(db,row,cutoff) if feed=="policy" and row.get("url") else row)
                if not kept and not note:
                    note="该时点暂无已公开且已收录的记录" if historical else "暂无可用记录"
                if feed in DOCS:
                    providers=list(dict.fromkeys(p for r in kept for p in (r.get("provider") or SOURCES[feed]).split("、")))
                    label="、".join(providers or [SOURCES[s] for s in sources])
                else:
                    label=(kept[0].get("provider") if kept else None) or SOURCES[feed]
                sections.append(dict(kind=feed,source=label,asAt=stamp,note=note,rows=kept))
        return sections

    async def company(self, scope):
        async with self.locks.setdefault((scope,"company"),asyncio.Lock()):
            if scope not in self.orgs:
                number = scope[:6]
                hits = await self.egress.json("巨潮资讯", "https://www.cninfo.com.cn/new/information/topSearch/query",
                    method="POST",data={"keyWord":number,"maxNum":"10"},timeout=7)
                hit = next((h for h in hits if h["code"]==number and h.get("category")=="A股"),None)
                if not hit:
                    raise ValueError("no matching company")
                self.names[scope] = "".join((hit.get("zwjc") or "").split()) or self.names.get(scope,"")
                self.orgs[scope] = hit["orgId"]
            return self.orgs[scope]

    async def secondary(self, scope, feed):
        if feed=="emAnn":
            from .intel_providers.filings import EASTMONEY_FILINGS_URL, parse_eastmoney_filings
            raw = await self.egress.json("eastmoney",EASTMONEY_FILINGS_URL,timeout=8,
                params=dict(page_size="25",page_index="1",ann_type="A",stock_list=scope[:6],sr="-1"))
            out=[]
            for x in parse_eastmoney_filings(raw):
                if x["symbol"]!=scope:
                    continue
                name = x["meta"].get("stockName")
                if name:
                    self.names[scope] = name
                at = x["publishedAtNs"]//1000000
                dt = datetime.fromtimestamp(at/1000,CN)
                release = at+999 if dt.time()!=datetime.min.time() else at+86400000
                out.append(item(x["title"],url=x["url"],at=at,availableAt=release))
            return out
        if not self.names.get(scope):
            try:
                await self.company(scope)
            except (ContractError,ValueError,OSError,TimeoutError):
                pass
        keyword=self.names.get(scope) or scope[:6]
        config=dict(uid="",keyword=keyword,type=["cmsArticleWebOld"],client="web",clientType="web",
            clientVersion="curr",param={"cmsArticleWebOld":dict(searchScope="default",sort="date",
                pageIndex=1,pageSize=30,preTag="<em>",postTag="</em>")})
        raw=await self.egress.bytes("eastmoney","https://search-api-web.eastmoney.com/search/jsonp",
            params=dict(cb="callback",param=json.dumps(config,ensure_ascii=False,separators=(",",":"))),
            headers={"Referer":"https://so.eastmoney.com/"},timeout=8)
        text=raw.decode("utf8").strip()
        if text.startswith("callback("):
            text=text[9:].rstrip(");")
        result=json.loads(text)["result"]
        out=[]
        for a in result.get("cmsArticleWebOld",result.get("cmsArticleWeb",[])):
            try:
                title=html.unescape(re.sub("<[^>]*>","",a["title"])).strip()
                at=clock(a["date"])
                url=web_link(a["url"])
                if url and title:
                    out.append(item(title,url=url,at=at,availableAt=at+999))
            except (KeyError,ValueError,TypeError):
                continue
        return out

    async def purchases(self, scope, feed):
        from .sources.tencent import QUOTES_URL, parse_tencent_quotes

        insider = feed == "insider_purchases"
        date_field = "CHANGE_DATE" if insider else "END_DATE"
        condition = '(CHANGE_SHARES>0)' if insider else '(DIRECTION="增持")'
        if scope != "market":
            condition += f'(SECURITY_CODE="{scope[:6]}")'
        else:
            today = datetime.now(CN).date()
            start = today - timedelta(days=29)
            condition += f"({date_field}>='{start}')({date_field}<='{today}')"
        sort = [date_field, "GGEID"] if insider else [date_field, "SECURITY_CODE", "HOLDER_NAME", "NOTICE_DATE"]
        params = {"reportName":"RPT_EXECUTIVE_HOLD_DETAILS" if insider else "RPT_SHARE_HOLDER_INCREASE",
                  "columns":"ALL", "filter":condition, "sortColumns":",".join(sort),
                  "sortTypes":",".join(["-1"]*len(sort)), "pageSize":500 if scope=="market" else 100}
        records = []
        page = 1
        while True:
            response = await self.egress.json(SOURCES[feed], "https://datacenter-web.eastmoney.com/api/data/v1/get",
                                              params={**params,"pageNumber":page}, timeout=9)
            if not response.get("success"):
                if page == 1 and response.get("code") == 9201:
                    return []
                raise ValueError("share purchase list unavailable")
            packet = response["result"]
            records.extend(packet["data"])
            if scope != "market" or page >= int(packet["pages"]):
                break
            page += 1
        rows = []
        seen = set()
        for record in records:
            key = json.dumps(record, sort_keys=True)
            if key in seen:
                continue
            seen.add(key)
            number = record["SECURITY_CODE"]
            if not re.fullmatch(r"[0-9]{6}", number):
                continue
            symbol = code_of(number)
            if not A_SHARE.fullmatch(symbol[-2:].lower()+number) or scope not in {"market",symbol}:
                continue
            holder = record.get("PERSON_NAME" if insider else "HOLDER_NAME")
            shares = num(record.get("CHANGE_SHARES" if insider else "CHANGE_NUM"))
            if not holder or not shares or shares <= 0:
                continue
            if not insider:
                shares *= 10000  # shareholder report uses ten thousand shares
            average = num(record.get("AVERAGE_PRICE" if insider else "TRADE_AVERAGE_PRICE"))
            amount = num(record.get("CHANGE_AMOUNT")) if insider else None
            basis = "reported" if amount is not None else None
            if amount is None and average and average > 0:
                amount, basis = shares * average, "average"
            date = record.get(date_field)
            notice = record.get("NOTICE_DATE")
            relation = " · ".join(str(record[k]) for k in ("DSE_PERSON_NAME","POSITION_NAME","PERSON_DSE_RELATION") if record.get(k))
            rows.append(item(record["SECURITY_NAME" if insider else "SECURITY_NAME_ABBR"], symbol=symbol,
                             at=clock(date[:10]) if date else None, amount=amount,
                             increase={"holder":holder, "shares":shares, "averagePrice":average, "amountBasis":basis,
                                       "noticeDate":notice[:10] if notice else None, "relationship":relation or None}))
        tickers = {r["symbol"][-2:].lower()+r["symbol"][:6] for r in rows}
        if tickers:
            ordered = sorted(tickers)
            quotes = {}
            for i in range(0,len(ordered),60):
                try:
                    raw = await self.egress.bytes("tencent", QUOTES_URL+",".join(ordered[i:i+60]), timeout=6)
                    quotes.update(parse_tencent_quotes(raw.decode("gb18030", errors="replace")))
                except (ValueError, OSError, ContractError, TimeoutError):
                    continue
            for row in rows:
                quote = quotes.get(row["symbol"][-2:].lower()+row["symbol"][:6])
                if quote and quote.get("asOfNs"):
                    row["increase"].update(latestPrice=quote["price"], quoteAt=quote["asOfNs"] // 1_000_000)
                    row["percent"] = quote["changePct"]
        return rows

    async def fetch(self, scope, feed, until=None):
        async def get(url, **kw):
            return await self.egress.json(SOURCES[feed],url,timeout=9,**kw)
        number = scope.split(".")[0]
        if feed in INCREASE_FEEDS:
            return await self.purchases(scope, feed)
        if feed == "policy":
            raw=await self.egress.bytes("ndrc",NDRC,timeout=6,public_only=True,allow_redirects=False,max_bytes=2000000)
            return policies(raw,now_ms())
        if feed == "financing":
            result = await get("https://datacenter-web.eastmoney.com/api/data/v1/get", params={
                "reportName": "RPTA_WEB_RZRQ_GGMX", "columns": "DATE,SECUCODE,SECNAME,RZJME",
                "pageNumber": 1, "pageSize": 100, "sortColumns": "DATE,RZJME", "sortTypes": "-1,-1"})
            if not result.get("success") or not result.get("result"):
                raise ValueError("financing data unavailable")
            records = result["result"]["data"]
            day = max(r["DATE"][:10] for r in records)
            rows = []
            for record in records:
                code = str(record["SECUCODE"]).upper()
                amount = num(record["RZJME"])
                if record["DATE"][:10] != day or not STOCK_RE.fullmatch(code):
                    continue
                if A_SHARE.fullmatch(code[-2:].lower()+code[:6]) and amount is not None and amount > 0:
                    rows.append(item(record["SECNAME"], symbol=code, amount=amount, at=clock(day)))
            return sorted(rows, key=lambda row: row["amount"], reverse=True)[:20]
        if feed in {"buybacks", "increases"}:
            term = "回购" if feed == "buybacks" else "增持"
            base = "https://www.cninfo.com.cn"
            result = await get(base+"/new/hisAnnouncement/query", method="POST", headers={"Referer": base+"/"},
                               data={"column":"szse", "tabName":"fulltext", "pageNum":"1", "pageSize":"50",
                                     "searchkey":term, "isHLtitle":"false", "sortName":"time", "sortType":"desc"})
            records = result["announcements"]
            if records is None and result.get("totalAnnouncement") != 0:
                raise ValueError("disclosure list unavailable")
            seen, rows = set(), []
            for a in records or []:
                title = html.unescape(re.sub("<[^>]*>", "", a["announcementTitle"]))
                number, path = a["secCode"], a.get("adjunctUrl") or ""
                if not re.fullmatch(r"[0-9]{6}", number) or not path.startswith("finalpage/") or term not in title:
                    continue
                symbol = code_of(number)
                if not A_SHARE.fullmatch(symbol[-2:].lower()+number) or path in seen:
                    continue
                if re.search("法律意见|核查意见|贷款承诺|前十名|登记日|股权激励|限制性股票|员工持股计划|债券|可转债", title):
                    continue
                seen.add(path)
                rows.append(item(title, detail=a["secName"], at=int(a["announcementTime"]), symbol=symbol,
                                 url="https://static.cninfo.com.cn/"+path))
            return rows
        if feed == "buyers":
            try:
                ranks = await get(SINA_FLOW+"ssl_bkzj_ssggzj", params={
                    "page":1, "num":100, "sort":"r0_net", "asc":0, "bankuai":"", "shichang":""})
                stocks = [r for r in ranks if A_SHARE.fullmatch(r["symbol"]) and num(r.get("r0_net")) is not None]
                if stocks:
                    return [item(r["name"], symbol=r["symbol"][2:]+"."+r["symbol"][:2].upper(), amount=num(r["r0_net"]),
                                 percent=100*float(r["changeratio"]), provider="新浪财经 · 主力口径") for r in stocks[:20]]
            except (ValueError, TypeError, KeyError, ContractError):
                pass
        if feed in {"sectors","buyers"}:
            sector = feed=="sectors"
            p = dict(pn=1,pz=20,po=1,np=1,fltt=2,invt=2,fid="f3" if sector else "f62",
                     fs="m:90+t:2" if sector else "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23",
                     fields="f12,f14,f3,f62,f104,f105,f124")
            try:
                j = await get("https://push2.eastmoney.com/api/qt/clist/get",params=p)
                if not (j.get("data") or {}).get("diff"):
                    raise ValueError("empty ranking")
            except Exception as ranking_error:
                if sector:
                    raw = await self.egress.bytes("新浪行业行情","https://vip.stock.finance.sina.com.cn/q/view/newSinaHy.php",timeout=8)
                    records = json.loads(raw.decode("gb18030").split("=",1)[1].strip().rstrip(";"))
                    ranks = [line.split(",") for line in records.values()]
                    return [item(x[1],percent=num(x[5]),detail="新浪行业行情 · "+x[2]+" 只成份股",provider="新浪行业行情")
                            for x in sorted(ranks,key=lambda a:float(a[5]),reverse=True)[:20]]
                # A bounded fallback avoids issuing thousands of requests. Mark its narrower universe.
                popular = (await self.fetch("market","hot"))[:10]
                async def daily_stock(row):
                    async with self.stock_gate:
                        daily = await self.fetch(row["symbol"],"daily")
                    if daily:
                        first = daily[0]
                        return item(row["title"],symbol=row["symbol"],amount=first["amount"],at=first["at"],
                                    detail="热门股样本 · "+first["title"],provider=first["provider"]+" · 同花顺热榜样本")
                candidates = await asyncio.gather(*(daily_stock(r) for r in popular),return_exceptions=True)
                valid = [r for r in candidates if isinstance(r,dict)]
                if not valid:
                    raise ValueError("no flow coverage") from ranking_error
                latest = max(r["at"] for r in valid)
                return sorted((r for r in valid if r["at"]==latest),key=lambda r:r["amount"],reverse=True)

            rows = j["data"]["diff"]
            return [item(x["f14"],symbol=None if sector else code_of(x["f12"]),percent=num(x["f3"]),
                         amount=num(x["f62"]),up=num(x["f104"]),down=num(x["f105"]),
                         at=int(x["f124"])*1000 if num(x.get("f124")) else None) for x in rows]
        if feed=="hot":
            j = await get("https://eq.10jqka.com.cn/open/api/hot_list/v1/hot_stock/a/hour/data.txt")
            return [item(x["name"],symbol=code_of(x["code"]),detail=(x.get("analyse") or "")[:280],
                         score=num(x.get("rate"))) for x in j["data"]["stock_list"][:20]]
        if feed=="trends":
            raw = await self.egress.bytes(SOURCES[feed], "https://top.baidu.com/board", params={"tab":"realtime"}, timeout=8)
            data = re.search(r"<!--s-data:(.*?)-->",raw.decode("utf-8"),re.S)
            if not data:
                raise ValueError("trend list missing")
            topics = json.loads(data[1])["data"]["cards"][0]["content"]
            relevant = re.compile("财经|交易所|降息|加息|股价|股市|股指|上市|经济|投资|银行|资本|芯片|半导体|新能源|黄金|油价|汇率|关税|人工智能|科技|机器人|财报|营收|利润|楼市|楼价|房地产|航天|人民币|英伟达|AI")
            return [item(x["word"],url=web_link(x.get("rawUrl") or x.get("url") or ""),score=num(x.get("hotScore")))
                    for x in topics if relevant.search(x.get("word","")+" "+x.get("desc",""))][:12]
        if feed=="headlines":
            j = await get("https://feed.mix.sina.com.cn/api/roll/get",params=dict(pageid=153,lid=2516,num=25,page=1))
            return [item(x["title"],url=web_link(x["url"]),at=int(x["ctime"])*1000) for x in j["result"]["data"]]
        if feed=="news":
            market = scope[-2:].lower()
            raw = await self.egress.bytes(SOURCES[feed],"https://vip.stock.finance.sina.com.cn/corp/view/vCB_AllNewsStock.php",
                                          params={"symbol":market+number,"Page":1},timeout=9)
            from bs4 import BeautifulSoup
            box = BeautifulSoup(raw.decode("gb18030",errors="replace"),"html.parser").select_one(".datelist")
            if box is None:
                raise ValueError("news list missing")
            rows = []
            for link in box.select("a[href]"):
                date = re.search(r"\d{4}-\d\d-\d\d\s+\d\d:\d\d",str(link.previous_sibling))
                url = web_link(link["href"])
                if date and url:
                    at = clock(" ".join(date[0].split()))
                    rows.append(item(link.get_text(strip=True),url=url,at=at,availableAt=at+59999))
            return rows[:30]
        if feed=="filings":
            base = "https://www.cninfo.com.cn"
            await self.company(scope)
            dates = {}
            if until:
                from calendar import monthrange
                last = until.date().replace(day=monthrange(until.year,until.month)[1])
                dates["seDate"] = (last-timedelta(days=120)).isoformat()+"~"+last.isoformat()
            j = await get(base+"/new/hisAnnouncement/query",method="POST",headers={"Referer":base+"/"},
                          data=dict(stock=number+","+self.orgs[scope],column={"SH":"sse","SZ":"szse","BJ":"bse"}[scope[-2:]],
                                    tabName="fulltext",pageNum="1",pageSize="50" if until else "30",isHLtitle="false",**dates))
            rows = []
            for a in j["announcements"] or []:
                if a["secCode"] != number:
                    continue
                at = int(a["announcementTime"])
                day = datetime.fromtimestamp(at/1000,CN).date()
                available = clock((day+timedelta(days=1)).isoformat())
                rows.append(item(html.unescape(re.sub("<[^>]*>","",a["announcementTitle"])),at=at,availableAt=available,
                                 url="https://static.cninfo.com.cn/"+a["adjunctUrl"].lstrip("/")))
            return rows
        intraday = feed=="intraday"
        exchange = "1" if scope.endswith(".SH") else "0"
        params = dict(secid=exchange+"."+number,klt=1 if intraday else 101,lmt=0 if intraday else 120,
                      fields1="f1,f2,f3,f7",fields2="f51,f52,f53,f54,f55,f56")
        host = "push2" if intraday else "push2his"
        ticker = scope[-2:].lower()+number
        try:
            options = {"daima":ticker, "page":1, "num":250 if intraday else 120}
            if intraday:
                packet = await get(SINA_FLOW+"ssx_ggzj_fszs", params=options)
                samples = {}
                for record in packet[1]:
                    day = record["opendate"]
                    ratio = num(record.get("ratioamount"))
                    net, share = num(record.get("netamount")), num(record.get("r0_ratio"))
                    if ratio and net is not None and share is not None:
                        samples[day+" "+record["ticktime"][:5]] = net/ratio*share
                if samples:
                    return flow_rows(sorted(samples.items()), True, "新浪财经 · 依披露净流入占比估算")
            else:
                records = await get(SINA_FLOW+"ssl_qsfx_zjlrqs", params={**options,"sort":"opendate","asc":0})
                samples = [(r["opendate"], num(r.get("r0_net"))) for r in records]
                if samples:
                    return flow_rows(sorted(samples), False, "新浪财经 · 主力口径")
        except (KeyError, IndexError, ValueError, TypeError, ContractError):
            pass
        j = await get(f"https://{host}.eastmoney.com/api/qt/stock/fflow/kline/get",params=params,
                      headers={"Referer":"https://data.eastmoney.com/"})
        data = j["data"]
        if not data or data.get("code")!=number:
            raise ValueError("no matching quote")
        samples = [(fields[0], num(fields[1])) for fields in (line.split(",") for line in data["klines"])]
        return flow_rows(samples, intraday, "东方财富")


def flow_rows(samples, intraday, provider):
    points = {}
    rows = []
    for date, amount in samples:
        if amount is None:
            continue
        at = clock(date if intraday else date+" 15:00")
        points[date] = amount
        five = None
        if intraday:
            start = datetime.fromisoformat(date)-timedelta(minutes=5)
            baseline = points.get(start.strftime("%Y-%m-%d %H:%M"))
            if start.strftime("%H:%M")=="09:30" and baseline is None:
                baseline = 0
            if start.strftime("%H:%M")=="13:00":
                baseline = points.get(date[:10]+" 11:30")
            if baseline is not None:
                five = amount-baseline
        rows.append(item(date,at=at,amount=amount,five=five,provider=provider))
    return rows[::-1]


def num(value):
    try:
        return float(value)
    except (TypeError,ValueError):
        return None
