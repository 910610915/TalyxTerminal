from pathlib import Path

"""Fetch public archives with TALYX parsers, store exclusively in v23. No live app calls."""

from sources import HERE, ALL, symbol, checked, read, digest
import json
import urllib.request as u, urllib.parse as parse, asyncio, sqlite3, os, time, datetime as dt
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from modules.market.backend.intelligence import Intelligence, CN, clock
from bs4 import BeautifulSoup

folder = HERE / "public"
folder.mkdir(exist_ok=True)


def dump(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=1), encoding="utf8")


def download(path, url, params=None, data=None, headers=None, method=None, **kw):
    if params:
        url += "?" + parse.urlencode(params)
    body = parse.urlencode(data).encode() if data else None
    if path.exists() and path.with_suffix(".meta.json").exists():
        checked(
            digest(path) == read(path.with_suffix(".meta.json"))["sha"],
            "tampered cache",
        )
        return path.read_bytes()
    for attempt in range(2):
        try:
            hh = {
                "User-Agent": "Mozilla/5.0",
                "Referer": "https://www.cninfo.com.cn/"
                if data
                else "https://finance.sina.com.cn/",
                **(headers or {}),
            }
            with u.urlopen(
                u.Request(url, data=body, headers=hh, method=method), timeout=8
            ) as response:
                raw = response.read()
            if data:
                json.loads(raw)
            elif b"datelist" not in raw:
                raise ValueError("missing news list")
            path.write_bytes(raw)
            dump(
                path.with_suffix(".meta.json"),
                dict(
                    url=url,
                    params=data,
                    sha=digest(path),
                    received=int(time.time() * 1000),
                ),
            )
            return raw
        except Exception:
            if attempt:
                raise
            time.sleep(0.4)


class OfflineFeed:
    def __init__(self, c):
        self.c = c

    async def bytes(self, source, url, **kw):
        return self.news

    async def json(self, source, url, **kw):
        kind = "org" if "topSearch" in url else "filings"
        return json.loads(download(folder / f"{self.c}-{kind}.bin", url, **kw))


async def stock(c):
    # Use original parser in memory. Split each 40-item page so its UI cap of 30 cannot drop ten rows.
    feed = OfflineFeed(c)
    api = object.__new__(Intelligence)
    api.egress = feed
    api.orgs = {}
    scope = symbol(c)
    out = dict(news=[], filings=[], errors=[])
    try:
        for page in range(1, 26):
            raw = download(
                folder / f"{c}-news{page}.bin",
                "https://vip.stock.finance.sina.com.cn/corp/view/vCB_AllNewsStock.php",
                params=dict(symbol=c, Page=page),
            )
            box = BeautifulSoup(
                raw.decode("gb18030", "replace"), "html.parser"
            ).select_one(".datelist")
            links = box.select("a[href]")
            parsed = []
            for start in range(0, len(links), 30):
                chunk = (
                    '<div class="datelist">'
                    + "".join(
                        str(a.previous_sibling) + str(a)
                        for a in links[start : start + 30]
                    )
                    + "</div>"
                )
                feed.news = chunk.encode("gb18030", errors="replace")
                parsed += await api.fetch(scope, "news")
            checked(parsed, "news page empty")
            if page > 1 and all(
                x["url"] in {z["url"] for z in out["news"]} for x in parsed
            ):
                out["errors"].append("repeated news page")
                break
            out["news"] += parsed
            if min(t["at"] for t in parsed) < clock("2026-12-04"):
                break
        out["news"] = list(
            {
                v["url"]: v
                for v in reversed(out["news"])
                if v["at"] >= clock("2026-12-04")
            }.values()
        )
    except Exception as e:
        out["errors"].append("news " + str(e))
    try:
        out["filings"] = [
            r
            for r in await api.fetch(
                scope, "filings", dt.datetime(2026, 12, 11, tzinfo=CN)
            )
            if clock("2026-12-03") <= r["at"] < clock("2026-12-12")
        ]
    except Exception as e:
        out["errors"].append("filings " + str(e))
    dump(folder / f"{c}.json", out)
    print(c, len(out["news"]), len(out["filings"]), out["errors"], flush=True)


def archive():
    path = (
        Path(os.environ["LOCALAPPDATA"])
        / "TALYX/Data/modules/market/market-intelligence.sqlite"
    )
    allowed = {symbol(c) for c in ALL}
    rows = []
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        for c, k, key, t, p in db.execute(
            "SELECT scope,feed,id,known,payload FROM versions WHERE known BETWEEN ? AND ? ORDER BY known",
            (clock("2026-12-03"), clock("2026-12-11 15:00")),
        ):
            if c in allowed:
                rows.append([c, k, key, t, json.loads(p)])
        for k, t, p in db.execute(
            "SELECT feed,observed,data FROM snapshots WHERE scope='market' AND feed IN ('hot','buyers') AND observed<=? ORDER BY observed",
            (clock("2026-12-11 15:00"),),
        ):
            for r in json.loads(p):
                if r.get("symbol") in allowed:
                    rows.append(
                        [
                            r["symbol"],
                            k,
                            str(t),
                            t,
                            {
                                key: v
                                for key, v in r.items()
                                if key
                                in ("title", "amount", "percent", "provider", "symbol")
                            },
                        ]
                    )
    dump(HERE / "archive.json", rows)


if __name__ == "__main__":
    if not (HERE / "archive.json").exists():
        archive()
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda c: asyncio.run(stock(c)), ALL))
