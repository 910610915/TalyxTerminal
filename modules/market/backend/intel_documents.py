import asyncio
import hashlib
import io
import json
import logging
import re
import sqlite3
from contextlib import closing
from decimal import Decimal
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from vocabulary.intel_events import compact, feature

from .intel_hub import DAY, clock, ms

N = r"(-?\d[\d,]*(?:\.\d+)?)"


def number(x):
    return Decimal(x.replace(",", ""))


def q3(text, code):
    t = compact(text)
    period=re.search(r"(20\d\d)年第三季度报告",t[:240])
    if (
        not re.search(r"(?<!\d)"+code[:6]+r"(?!\d)",t[:480])
        or not period
        or "年初至报告期末" not in t
    ):
        raise ValueError("scope or period")
    header = t[: t.index("营业收入")]
    if "单位:千元" in header or "单位:人民币千元" in header:
        factor = 1000
    elif "单位:元" in header or "营业收入(元)" in t:
        factor = 1
    else:
        raise ValueError("unknown currency unit")
    out = {"unit": factor, "period": period[1]+"Q3"}
    for k, pat in [("revenue", "营业收入"), ("profit", "归属于上市公司股东的净利润")]:
        m = re.search(
            pat
            + r"(?:\(元\))?\s+"
            + N
            + r"\s+"
            + N
            + r"%?\s+"
            + N
            + r"\s+"
            + N
            + r"%?",
            re.sub(
                r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])",
                "",
                text.replace("（", "(").replace("）", ")"),
            ),
        )
        if not m:
            raise ValueError("unrecognized Q3 layout " + code + " " + k)
        a, b, c, d = map(number, m.groups())
        out[k] = dict(
            quarter=str(a * factor),
            quarterPct=str(b),
            ytd=str(c * factor),
            ytdPct=str(d),
        )
    return out


def details(text):
    t = compact(text)
    out = {}
    for k, pattern in [
        ("成交额（元）", r"(?:增持股份成交金额为|成交总额为)(?:人民币)?" + N + "元"),
        ("累计回购（股）", r"累计回购(?:公司股份)?" + N + "股"),
        ("已增持（股）", r"增持公司股份" + N + "股"),
        ("累计偏离（%）", r"偏离值累计达" + N + "%"),
        (
            "归母净利同比（%）",
            r"归属于上市公司股东的净利润[\d.]+亿元,同比(下降|增长)" + N + "%",
        ),
    ]:
        m = re.search(pattern, t)
        if m:
            out[k] = str(number(m.groups()[-1]) * (-1 if m[1] == "下降" else 1))
    return out



LOG=logging.getLogger(__name__)
NDRC="https://www.ndrc.gov.cn/xxgk/zcfb/tz/"
ALLOWED={"finance.eastmoney.com","finance.sina.com.cn","cj.sina.cn","static.cninfo.com.cn","www.ndrc.gov.cn"}
FIN=re.compile(r"(20\d{2})年(?:第?三季度|三季报)报告(?:[（(]修订[版稿][）)])?$")

def secure_url(url):
    if url.startswith("http://"):
        return "https://"+url[7:]
    return url

def url_ok(url):
    try:
        x=urlsplit(secure_url(url))
        return x.scheme=="https" and x.hostname in ALLOWED and not x.username and not x.password and x.port in (None,443)
    except (TypeError,ValueError,AttributeError):
        return False

def policies(raw,received):
    soup=BeautifulSoup(raw.decode("utf8"),"html.parser")
    by_url={}
    for link in soup.select("a[href]"):
        title=" ".join(link.get_text(strip=True).split())
        d=re.search(r"20\d\d/\d\d/\d\d",link.parent.get_text(strip=True))
        url=urljoin(NDRC,link.get("href"))
        if not (d and title.startswith("关于") and url_ok(url) and urlsplit(url).hostname=="www.ndrc.gov.cn"):
            continue
        at=ms(d[0].replace("/","-"))
        info=feature("market",title,"政策",True)
        by_url[url]=dict(title=title,at=at,availableAt=at+DAY,url=url,
            provider="国家发展改革委",detail="重点 · "+info["type"]+" · "+info["stage"]+"\n"+info["reason"]+"\n原文 · 国家发展改革委 · "+url)
    return sorted(by_url.values(),key=lambda x:-x["at"])[:25]


def extract(raw, scope, feed, row):
    title=row["title"]
    url=row["url"]
    pdf=urlsplit(url).hostname=="static.cninfo.com.cn"
    if pdf:
        from pypdf import PdfReader
        if feed!="filings" or not raw.startswith(b"%PDF-"):
            raise ValueError("not a filing")
        pdf_file=PdfReader(io.BytesIO(raw))
        body="\n".join((page.extract_text() or "") for page in pdf_file.pages[:4])
        if not re.search(r'(?<!\d)'+scope[:6]+r'(?!\d)',compact(body)[:480]):
            raise ValueError("filing code mismatch")
    else:
        soup=BeautifulSoup(raw,"html.parser")
        container=soup.select_one(".TRS_Editor,.TRS_UEDITOR,.txt_edit,.article-content" if feed=="policy" else
            "#ContentBody,#artibody,.article-body,#artibodyBox,.article,.art_content,.article-content,#article,.article_content")
        if not container:
            raise ValueError("unrecognized article")
        for node in container.select("script,style,nav,iframe,form"):
            node.decompose()
        body="\n".join(p.get_text(" ",strip=True) for p in container.select("p"))
        if feed=="policy" and not body.strip():
            body=container.get_text(" ",strip=True)
    excerpt=" ".join(body.split())
    if len(excerpt)<30:
        raise ValueError("empty body")
    lines=[]
    period=FIN.search(compact(title))
    if period and pdf:
        try:
            facts=q3(body,scope)
            if facts["period"][:4]!=period[1]:
                raise ValueError("wrong year")
            def field(k,label):
                v=facts[k]
                return label+" "+format(Decimal(v["quarter"]),",f")+" 元（同比 "+v["quarterPct"]+"%） · 累计 "+format(Decimal(v["ytd"]),",f")+" 元（同比 "+v["ytdPct"]+"%）"
            lines.extend(["数据 · "+period[1]+" 年第三季度 · 累计为年初至报告期末",
                          "数据 · "+field("revenue","营业收入"),"数据 · "+field("profit","归母净利润")])
        except (ArithmeticError,ValueError,KeyError):
            pass
    elif pdf and re.search("回购|增持|异常波动",title):
        for key,value in details(body).items():
            if "偏离" in key and "异常波动" not in title:
                continue
            if ("回购" in key and "回购" not in title) or ("增持" in key and "增持" not in title):
                continue
            lines.append("数据 · "+key+" "+value)
    elif feed=="policy":
        words=[w for w in ("新型储能","电力市场","虚拟电厂","对外投资","养老","托育","一老一小") if w in excerpt]
        if words:
            lines.append("关键词 · "+"、".join(words))
    lines.append("摘录 · "+excerpt[:190]+("…" if len(excerpt)>190 else ""))
    return "\n".join(lines)


class Documents:
    def __init__(self,owner):
        self.owner=owner
        self.pending={}
        self.gate=asyncio.Semaphore(3)
        with closing(sqlite3.connect(owner.path)) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS evidence22(
              scope TEXT,feed TEXT,url TEXT,revision TEXT,seen INTEGER,body TEXT,sha TEXT,
              PRIMARY KEY(scope,feed,url,revision))""")

    @staticmethod
    def revision(row):
        return hashlib.sha256(json.dumps([row["at"],row["title"],row.get("provider")],ensure_ascii=False).encode()).hexdigest()

    def select(self,scope):
        out=[]
        with closing(sqlite3.connect(self.owner.path,timeout=8)) as db:
            db.execute("BEGIN")
            now=clock()
            for feed in (("policy",) if scope=="market" else ("news","filings")):
                _,rows=self.owner.history(scope,feed,now,observed=True,db=db)
                used=set()
                for row in rows:
                    url=row.get("url","")
                    if not url_ok(url) or row.get("availableAt",0)>now:
                        continue
                    if feed=="filings":
                        if urlsplit(url).hostname!="static.cninfo.com.cn":continue
                        if FIN.search(compact(row["title"])):bucket="financial"
                        elif re.search("回购|增持|异常波动",row["title"]):bucket="filing"
                        else:continue
                    elif feed=="news":
                        if not row.get("provider") or (row.get("detail") or "").startswith("相关报道"):continue
                        bucket="news" if "news" not in used else "second"
                    else:bucket="policy" if "policy" not in used else "next"
                    if bucket in used:continue
                    used.add(bucket)
                    key=(scope,feed,url,self.revision(row))
                    existing=db.execute("SELECT seen,body FROM evidence22 WHERE scope=? AND feed=? AND url=? AND revision=?",key).fetchone()
                    if existing and (existing[1] or now-existing[0]<3600000):continue
                    out.append((key,row))
        return out

    def save(self,key,text,digest):
        scope,feed,url,revision=key
        with closing(sqlite3.connect(self.owner.path,timeout=8)) as db,db:
            db.execute("BEGIN IMMEDIATE")
            now=clock()
            if text and feed!="policy":
                latest=db.execute("SELECT v.payload,v.known,q.seen FROM versions v LEFT JOIN quality_seen q USING(scope,feed,id,known) WHERE v.scope=? AND v.feed=? AND v.id=? ORDER BY known DESC LIMIT 1",key[:3]).fetchone()
                if not latest or not latest[2] or latest[2]>now:return
                payload=json.loads(latest[0])
                if self.revision(payload)!=revision or now<=latest[1]:return
                payload["detail"]=(payload.get("detail") or "").split("\n摘录证据\n")[0]+"\n摘录证据\n"+text
                db.execute("INSERT INTO versions VALUES (?,?,?,?,?)",(scope,feed,url,now,json.dumps(payload,ensure_ascii=False)))
                db.execute("INSERT INTO quality_seen VALUES (?,?,?,?,?)",(scope,feed,url,now,now))
            db.execute("INSERT OR REPLACE INTO evidence22 VALUES(?,?,?,?,?,?,?)",(*key,now,text,digest))

    async def fetch(self,key,row):
        scope,feed,url,revision=key
        async with self.gate:
            try:
                raw=await self.owner.egress.bytes("cninfo" if feed=="filings" else feed,secure_url(url),timeout=6,
                    public_only=True,allow_redirects=False,max_bytes=5000000 if feed=="filings" else 2000000)
                text=await asyncio.to_thread(extract,raw,scope,feed,row)
                digest=hashlib.sha256(raw).hexdigest()
            except Exception as exc:
                LOG.debug("No supplemental document for %s %s (%s)",scope,feed,type(exc).__name__)
                text=digest=""
            await asyncio.to_thread(self.save,key,text,digest)

    async def enrich(self,scope):
        jobs=[]
        for key,row in await asyncio.to_thread(self.select,scope):
            if key not in self.pending:
                if len(self.pending)>=18:continue
                task=asyncio.create_task(self.fetch(key,row))
                self.pending[key]=task
                def done(t,k=key):
                    self.pending.pop(k,None)
                    if not t.cancelled() and t.exception():
                        LOG.info("Document cache write failed for %s",k[0])
                task.add_done_callback(done)
            jobs.append(self.pending[key])
        if jobs:
            await asyncio.wait(jobs,timeout=1.6)

    def policy(self,db,row,cutoff):
        x=db.execute("SELECT body FROM evidence22 WHERE scope='market' AND feed='policy' AND url=? AND revision=? AND seen<=?",
                     (row["url"],self.revision(row),cutoff)).fetchone()
        if x and x[0]:
            return dict(row,detail=row["detail"]+"\n"+x[0])
        return row
