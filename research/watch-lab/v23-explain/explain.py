"""Offline, read-only enrichment. One bounded queue per input, no return route to the detector."""

import json, sys, math, threading, queue
from collections import defaultdict, Counter
from statistics import median
from core import LAB, ROOT, GRID, DAYS, checked, read, digest

sys.path.append(str(LAB / "v23"))
from sources import ALL, PEERS, REQUIRED, symbol, stamp

V = LAB / "v23"
FEEDS = {
    "sector": "板块与相对强弱",
    "market": "沪深 300",
    "news": "个股新闻",
    "filings": "公司公告",
    "hot": "热榜",
    "flow": "资金快照",
}
H = 3600000


def key(e):
    return f"{e['code']}/{e['date']}/{e['i']}/{e['kind']}"


def validated(path, code):
    m = read(path.with_suffix(".meta.json"))
    checked(
        "symbol=" + code + "&scale=1&" in m["url"] and m["sha"] == digest(path),
        "quote integrity",
    )
    rows = read(path)["result"]["data"]
    points = {r["day"]: float(r["close"]) for r in rows}
    checked(
        len(rows) == len(points)
        and all(math.isfinite(p) and p > 0 for p in points.values()),
        "bad minute data",
    )
    return {
        d: {
            i: points[k]
            for i, t in enumerate(GRID)
            if (k := d + " " + t + ":00") in points
        }
        for d in DAYS[3:]
    }


def move(a, i):
    if i < 5 or i - 5 < 120 <= i or not a.get(i) or not a.get(i - 5):
        return None
    return round((a[i] / a[i - 5] - 1) * 100, 6)


def sector(e, prices):
    name, basket = PEERS[e["code"]]
    i = e["i"]
    if i - 5 < 120 <= i:
        return None
    v = {
        c: r
        for c in basket
        if c != e["code"]
        and (r := move(prices.get(c, {}).get(e["date"], {}), i)) is not None
    }
    if len(v) < 3:
        return None
    m = median(v.values())
    same = sum(e["side"] * p > 0 for p in v.values()) if e["side"] else None
    return dict(
        name=name,
        median=m,
        relative=round(e["five"] - m, 6),
        same=same,
        n=len(v),
        total=len(basket),
        moves=v,
    )


def visible(feed, e, items):
    now = stamp(e["date"], e["i"])
    c = e["code"]
    window = {"news": 6 * H, "filings": 36 * H, "hot": 18 * H, "flow": 600000}[feed]
    hits = {}
    for row in items:
        at = row.get("at", row["known"])
        t = max(row["known"], row.get("availableAt", 0), at)
        if not 0 <= now - t <= window:
            continue
        if feed == "news" and ALL[c] not in row["title"] and c[2:] not in row["title"]:
            continue
        r = dict(time=t, title=row["title"], origin=row["origin"], url=row.get("url"))
        if feed == "flow":
            if now - at > window or (now + 8 * H) // (24 * H) != (at + 8 * H) // (
                24 * H
            ):
                continue
            field = "five" if row["kind"] == "intraday" else "amount"
            amount = row.get(field)
            if not isinstance(amount, (int, float)) or not math.isfinite(amount):
                continue
            r.update(field=field, amount=amount, provider=row.get("provider"))
        ident = r["url"] or row["kind"]
        if ident not in hits or hits[ident]["time"] < t:
            hits[ident] = r
    return sorted(hits.values(), key=lambda x: -x["time"]) or None


class History:
    """Each provider is initialized on its own worker. Failure never blocks startup of core."""

    def __init__(self, sessions):
        self.sessions = sessions
        self.hashes = read(V / "sha256.json")

    def pinned(self, path):
        checked(
            digest(path) == self.hashes[path.relative_to(LAB).as_posix()],
            "archive integrity",
        )
        return read(path)

    def open(self, f):
        if f == "market":
            index = validated(ROOT / "index/sh000300-sina.bin", "sh000300")
            return lambda e: move(index[e["date"]], e["i"])
        if f == "sector":
            prices = defaultdict(dict)
            for s in self.sessions:
                prices[s.code][s.date] = dict(enumerate(b.close for b in s.bars))
            for c in REQUIRED:
                try:
                    prices[c] = validated(V / "source" / f"{c}-sina.bin", c)
                except (OSError, ValueError, KeyError, TypeError):
                    prices[c] = {}
            return lambda e: sector(e, prices)
        items = defaultdict(list)
        if f in ("news", "filings"):
            for c in ALL:
                try:
                    rows = self.pinned(V / "public" / f"{c}.json")[f]
                    items[c] = [
                        dict(r, known=r["availableAt"], kind=f, origin="公开时间回溯")
                        for r in rows
                    ]
                except (OSError, ValueError, KeyError, TypeError):
                    items[c] = None
            symbols = {symbol(c): c for c in ALL}
            try:
                extra = self.pinned(V / "archive.json")
            except (OSError, ValueError, KeyError):
                extra = []
            for s, k, _, t, row in extra:
                if k == f and s in symbols and items[symbols[s]] is not None:
                    items[symbols[s]].append(
                        dict(row, known=t, kind=k, origin="本地历史记录")
                    )
        else:
            symbols = {symbol(c): c for c in ALL}
            for s, k, _, t, row in self.pinned(V / "archive.json"):
                if s in symbols and (
                    k == "hot" if f == "hot" else k in ("intraday", "buyers")
                ):
                    items[symbols[s]].append(
                        dict(row, known=t, kind=k, origin="历史快照")
                    )

        def lookup(e):
            data = items[e["code"]]
            if data is None:
                raise OSError("missing archive")
            return visible(f, e, data)

        return lookup


class Worker:
    def __init__(self, opener, limit):
        self.q = queue.Queue(maxsize=limit)
        self.done = threading.Event()
        self.answers = {}
        self.dropped = 0
        self.errors = Counter()
        self.thread = threading.Thread(target=self.run, args=(opener,), daemon=True)
        self.thread.start()

    def run(self, opener):
        try:
            lookup = opener()
        except Exception as exc:
            self.errors[type(exc).__name__] += 1
            lookup = None
        while not self.done.is_set() or not self.q.empty():
            try:
                raw = self.q.get(timeout=0.02)
            except queue.Empty:
                continue
            event = json.loads(raw)
            identity = key(event)
            try:
                if lookup is None:
                    raise ConnectionError()
                value = lookup(event)
                result = (
                    {"state": "empty"}
                    if value is None
                    else {"state": "ok", "value": value}
                )
            except Exception as exc:
                self.errors[type(exc).__name__] += 1
                result = {
                    "state": "timeout" if isinstance(exc, TimeoutError) else "error"
                }
            self.answers[identity] = result

    def offer(self, raw):
        try:
            self.q.put_nowait(raw)
        except queue.Full:
            self.dropped += 1


class Sidecar:
    def __init__(self, opener, limits=None):
        self.workers = {
            f: Worker(lambda f=f: opener(f), (limits or {}).get(f, 4096)) for f in FEEDS
        }

    def put_nowait(self, raw):
        for w in self.workers.values():
            w.offer(raw)

    def collect(self, records):
        # Offline audit only, invoked after all core output has been compared.
        for w in self.workers.values():
            w.done.set()
        for w in self.workers.values():
            w.thread.join(15)
            checked(not w.thread.is_alive(), "worker cleanup")
            checked(len(w.answers) + w.dropped == len(records), "missing explanation")
        return {f: w.answers for f, w in self.workers.items()}
