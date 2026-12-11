from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import datetime as dt, json, hashlib, urllib.request, urllib.parse

D = Path(__file__).resolve().parent / "source"
sina = "https://finance.sina.com.cn/"
em = "https://quote.eastmoney.com/"
tx = "https://gu.qq.com/"
ths = "https://stockpage.10jqka.com.cn/"


def urls(code):
    sym = code[2:]
    sec = ("1." if code.startswith("sh") else "0.") + sym
    e = "https://push2his.eastmoney.com/api/qt/stock/"
    tr = f"trends2/get?secid={sec}&fields1=f1,f2,f3,f4,f5,f6,f7,f8,f9,f10,f11,f12,f13&fields2=f51,f52,f53,f54,f55,f56,f57,f58&ndays=1&iscr=0&iscca=0"
    sk = f"https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData?symbol={code}&scale="
    return {
        "tx1": (
            f"https://ifzq.gtimg.cn/appstock/app/kline/mkline?param={code},m1,,240",
            tx,
        ),
        "txtr": (
            f"https://web.ifzq.gtimg.cn/appstock/app/minute/query?code={code}",
            tx,
        ),
        "sina1": (sk + "1&ma=no&datalen=300", sina),
        "sina5": (sk + "5&ma=no&datalen=60", sina),
        "sinatr": (f"https://hq.sinajs.cn/list=ml_{code}", sina),
        "sinaqt": (f"https://hq.sinajs.cn/list={code}", sina),
        "emtr": (e + tr, em),
        "emk": (
            e
            + f"kline/get?secid={sec}&klt=1&fqt=0&beg=20261211&end=20261211&lmt=300&fields1=f1,f2,f3,f4,f5,f6&fields2=f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
            em,
        ),
        "ths": (f"https://d.10jqka.com.cn/v6/time/hs_{sym}/last.js", ths),
        "xq": (
            f"https://stock.xueqiu.com/v5/stock/chart/minute.json?symbol={code.upper()}&period=1d",
            "https://xueqiu.com/",
        ),
        "bd": (
            f"https://finance.pae.baidu.com/vapi/v1/getquotation?all=1&srcid=5353&pointType=string&group=quotation_minute_ab&query={sym}&code={sym}&market=ab&newFormat=1&finClientType=pc",
            "https://gushitong.baidu.com/",
        ),
    }


def fetch(job):
    name, url, ref = job
    path = D / (name + ".bin")
    meta = path.with_suffix(".meta.json")
    if path.exists() and meta.exists():
        return
    info = {"url": url, "referer": ref}
    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130.0 Safari/537.36",
                "Referer": ref,
                "Accept-Encoding": "identity",
            },
        )
        with urllib.request.urlopen(req, timeout=9) as r:
            data = r.read(4000000)
            info.update(
                status=r.status,
                date=r.headers.get("Date"),
                size=len(data),
                sha=hashlib.sha256(data).hexdigest(),
            )
        path.write_bytes(data)
        print(
            name,
            len(data),
            data[:105].decode("utf8", "replace"),
            data[-67:].decode("utf8", "replace"),
            flush=True,
        )
    except Exception as e:
        info.update(error=str(e))
        print(name, e, flush=True)
    info["received"] = dt.datetime.now(dt.timezone.utc).isoformat()
    meta.write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf8")


def run(jobs):
    with ThreadPoolExecutor(4) as p:
        list(p.map(fetch, jobs))


if __name__ == "__main__":
    run([("sz002261-" + k, u, r) for k, (u, r) in urls("sz002261").items()])
