"""Online layer. Takes only closed prices up to i, timestamped public records and one Tracker.push batch."""

from statistics import median
from sources import ALL, PEERS, HERE, read, symbol, stamp

H = 3600000
MODES = ("v22", "sector", "relative", "combined", "v23", "observed")


def archive():
    records = {c: [] for c in ALL}
    bysym = {symbol(c): c for c in ALL}
    for s, k, key, t, row in read(HERE / "archive.json"):
        if s in bysym and k in ("hot", "intraday", "news", "filings", "buyers"):
            records[bysym[s]].append(dict(row, feed=k, known=t, origin="存档"))
    for c in ALL:
        data = read(HERE / "public" / f"{c}.json")
        for k in ("news", "filings"):
            for r in data[k]:
                records[c].append(
                    dict(r, feed=k, known=r["availableAt"], origin="回溯")
                )
    return records


def evidence(c, now, items, side, observed=False):
    hits = {}
    for r in items:
        k = r["feed"]
        t = max(r["known"], r.get("availableAt", 0), r.get("at", 0))
        if t > now or (
            observed and (r["origin"] != "存档" or k in ("news", "filings"))
        ):
            continue
        if k == "news":
            if now - t > 6 * H or (
                ALL[c] not in r["title"] and c[2:] not in r["title"]
            ):
                continue
        elif k == "filings":
            if now - t > 36 * H:
                continue
        elif k == "hot":
            if now - t > 18 * H:
                continue
        elif k in ("intraday", "buyers"):
            if (
                now - t > 600000
                or now - r.get("at", t) > 600000
                or (now + 8 * H) // (24 * H) != (t + 8 * H) // (24 * H)
            ):
                continue
            if (
                side * ((r.get("five") if k == "intraday" else r.get("amount")) or 0)
                <= 0
            ):
                continue
        else:
            continue
        key = (k, r.get("url") or k)
        if key not in hits or t > hits[key]["t"]:
            hits[key] = dict(
                kind=k, t=t, title=r["title"], url=r.get("url"), origin=r["origin"]
            )
    return sorted(hits.values(), key=lambda r: -r["t"])


def context(c, d, e, prices, items):
    i, s = e["i"], e["side"]
    group, basket = PEERS[c]
    peers = {}
    for p in basket:
        assert p != c
        a = prices[p]
        if a.get(i) and a.get(i - 5):
            peers[p] = (a[i] / a[i - 5] - 1) * 100
    ok = len(peers) >= 3
    med = median(peers.values()) if ok else None
    breadth = sum(v * s > 0 for v in peers.values()) / len(peers) if ok else None
    rel = e["five"] - med if ok else None
    linked = ok and s * med >= 0.10 and breadth >= 0.60 and s * e["five"] >= 0.30
    strong = ok and s * rel >= 0.55 and s * med > -0.20
    joint = linked or strong
    now = stamp(d, i)
    info = evidence(c, now, items, s)
    observed = evidence(c, now, items, s, True)

    def allow(hits):
        return (
            bool(joint or (hits and s * rel >= 0.35 and s * med > -0.20))
            if ok
            else True
        )

    chosen = dict(
        v22=True,
        sector=linked or not ok,
        relative=strong or not ok,
        combined=joint or not ok,
        v23=allow(info),
        observed=allow(observed),
    )
    return dict(
        i=i,
        side=s,
        price=e["price"],
        five=e["five"],
        group=group,
        peers=peers,
        med=med,
        breadth=breadth,
        rel=rel,
        info=info,
        chosen=chosen,
        reason="同行不足，沿用原预警"
        if not ok
        else "板块联动 + 个股强势"
        if linked and strong
        else "板块联动"
        if linked
        else "个股相对强势"
        if strong
        else "信息佐证"
        if chosen["v23"]
        else "仅在面板显示",
    )


class Router:
    """Keep V2.2 throttle semantics, suppress confirmation only for a tip actually sent."""

    def __init__(self):
        self.clock = {}
        self.sent = set()
        self.events = []

    def step(self, i, batch, accept):
        if i == 120:
            self.clock.clear()
        confirmed = any(
            e["kind"] == "result" and e["label"] == "方向确认" and e["ref"] in self.sent
            for e in batch
        )
        for e in batch:
            k = e["kind"]
            if k not in ("tip", "signal"):
                continue
            s = e["side"]
            if k == "tip":
                if not accept:
                    continue
                self.sent.add(i)
            else:
                if confirmed or accept:
                    continue
                if e["stage"] == "同向延续":
                    strong = (
                        e["label"].startswith("放量")
                        or max(s * e["one"], s * e["five"]) >= 0.50
                    )
                    if not strong or i - self.clock.get(s, -100) <= 4:
                        continue
                elif not e["push"]:
                    continue
            self.clock[s] = i
            self.events.append((i, s, k))
