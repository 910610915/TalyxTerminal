"""Time-filtered market context shared by the board, Agent and alert reader."""

import logging
import math
import re
from bisect import bisect_right
from collections import defaultdict
from datetime import datetime, timedelta, timezone

CN = timezone(timedelta(hours=8))
SOURCE = "同花顺金融数据 API"
RANK = {"hour": "小时热榜", "hot": "日热榜", "surge": "小时飙升榜"}
LABEL = {**RANK, "up": "涨停池", "burst": "炸板池", "reasons": "异动解读", "indices": "行业概念"}


def stamp(t):
    return datetime.fromtimestamp(t / 1000, CN)


def text(s):
    if not isinstance(s, str) or not s.strip():
        raise ValueError("empty")
    return " ".join(s.split())


def integer(v):
    if type(v) != int or v < 0:
        raise ValueError("invalid count")
    return v


def number(v):
    x = float(v)
    if not math.isfinite(x):
        raise ValueError("invalid value")
    return x


def info(k, x):
    if k in RANK:
        rank = integer(x["rank"])
        if rank < 1:
            raise ValueError("rank")
        return f"第{rank}名 · 热度 {number(x['heat']):.12g}"
    if k == "up":
        opens = (
            f"开板{integer(x['open_times'])}次"
            if x.get("open_times") is not None
            else "开板次数未提供"
        )
        return (
            text(x["continue_day_text"])
            + " · "
            + opens
            + " · "
            + (x.get("limit_up_reason") or "暂无原因")
        )
    if k == "burst":
        opens = (
            f"开板{integer(x['open_times'])}次"
            if x.get("open_times") is not None
            else "开板次数未提供"
        )
        return f"首次封板 {text(x.get('first_seal_time') or '未知')} · 最近封板 {text(x.get('last_seal_time') or '未知')} · {opens}"
    if k == "reasons":
        return (
            text(x.get("tag_name") or "异动")
            + " · "
            + "、".join(text(w) for w in (x.get("keyword_list") or [])[:5] if w)
            + " · 待核实的解读："
            + text(x.get("analysis_content") or "解读暂缺")[:210]
        )
    if k == "indices":
        return f"指数涨跌幅 {number(x['price_change_ratio_pct']):+.2f}%"
    return ""


class Context:
    def __init__(self):
        self.history = defaultdict(list)
        self.errors = []
        # Candidate set only. Always verify membership at the requested point in time.
        self.by_stock = defaultdict(set)
        self.fast = defaultdict(list)

    def add(self, k, data, received):
        # No visibility before local receipt. The time of a provider snapshot is not a publication time.
        at = integer(data["timestamp"])
        if not at or at > received + 2000 or stamp(at).date() != stamp(received).date():
            raise ValueError("time")
        raw = data["item"]
        if not isinstance(raw, list) or data.get("pagination", {}).get("total", len(raw)) != len(
            raw
        ):
            raise ValueError("incomplete")
        rows = {}
        for x in raw:
            s = x["thscode"]
            if (
                not re.fullmatch(
                    r"\d{6}\.TI"
                    if k in ("industry", "cn_concept", "indices")
                    else r"\d{6}\.(SH|SZ|BJ|NQ)"
                    if re.fullmatch(r"m\d{6}", k)
                    else r"\d{6}\.(SH|SZ|BJ)",
                    s,
                )
                or s in rows
            ):
                raise ValueError("invalid symbol")
            title = s if k == "indices" else text(x.get("name") or x.get("stock_name"))
            rows[s] = (title, info(k, x))
            if k == "indices":
                rows[s] += (number(x["price_change_ratio_pct"]),)
        if k in RANK and {x["rank"] for x in raw} != set(range(1, len(raw) + 1)):
            raise ValueError("invalid ranks")
        if re.fullmatch(r"m\d{6}", k):
            for symbol in rows:
                self.by_stock[symbol].add(k[1:] + ".TI")
        self.history[k].append((received, at, rows))
        self.history[k].sort(key=lambda a: a[0])

    def get(self, k, t):
        h = self.history.get(k, [])
        i = bisect_right(h, t, key=lambda x: x[0]) - 1
        if i < 0:
            return None
        seen, at, rows = h[i]
        hm = stamp(t).strftime("%H:%M")
        trading = "09:15" <= hm <= "11:31" or "13:00" <= hm <= "15:02"
        ttl = (
            120
            if k in ("up", "burst")
            else 360
            if k in RANK or k in ("reasons", "indices")
            else 86400
        )
        if stamp(at).date() != stamp(t).date() or (trading and t - at > ttl * 1000) or at > t:
            return None
        if not trading and t - at > ttl * 1000 and ttl < 86400:
            if (
                hm < "11:31"
                or ("11:31" < hm < "13:00" and stamp(at).hour < 11)
                or (hm > "15:02" and stamp(at).hour < 14)
            ):
                return None
        return h[i]

    def add_fast(self, data, received):
        batch = Context()
        batch.add("indices", data, received)
        seen, at, rows = batch.history["indices"][-1]
        for code, row in rows.items():
            h = self.fast[code]
            h.append((seen, at, row))
            del h[:-16]

    def sections(self, s, t):
        result = []
        for k in LABEL:
            block = self.get(k, t)
            if not block and (k != "indices" or (not s and not self.fast)):
                continue
            seen, base_at, src = block or (0, 0, {})
            rows = []
            codes = [s] if s else src
            if k == "indices":
                codes = (
                    sorted(self.by_stock.get(s, ())) if s else sorted(src.keys() | self.fast.keys())
                )
            for code in codes:
                at, known, row = base_at, seen, src.get(code)
                if k == "indices":
                    h = self.fast.get(code, ())
                    i = bisect_right(h, t, key=lambda x: x[0]) - 1
                    if (
                        i >= 0
                        and at <= h[i][1] <= t
                        and t - h[i][1] <= 120000
                        and stamp(h[i][1]).date() == stamp(t).date()
                    ):
                        known, at, row = h[i]
                if row is None:
                    if k != "indices" or not s:
                        continue
                    title, detail = code, "板块行情暂缺"
                else:
                    title, detail = row[:2]
                if k == "indices":
                    catalog = next(
                        (
                            x
                            for cat in ("industry", "cn_concept")
                            if (x := self.get(cat, t)) and code in x[2]
                        ),
                        None,
                    )
                    if not catalog:
                        continue
                    title = catalog[2][code][0]
                    known = max(known, catalog[0])
                    if s:
                        members = self.get("m" + code[:6], t)
                        if not members or s not in members[2]:
                            continue
                        known = max(known, members[0])
                        if row is None:
                            at = members[1]
                    group = "行业" if catalog is self.get("industry", t) else "概念"
                    detail = (title + " · " if s else group + " · " + code + " · ") + detail
                if k in ("up", "burst"):
                    other = self.get("up" if k == "burst" else "burst", t)
                    if other and code in other[2]:
                        continue
                rows.append(
                    dict(
                        title=title,
                        detail=detail,
                        at=at,
                        availableAt=known,
                        provider=SOURCE,
                        **({"percent": row[2]} if k == "indices" and row is not None else {}),
                        symbol=s or (None if k == "indices" else code),
                    )
                )
            if rows:
                if k == "indices":
                    rows.sort(key=lambda r: ("percent" not in r, -r.get("percent", 0)))
                result.append(
                    dict(
                        kind="fy_" + k,
                        source=SOURCE,
                        rows=rows,
                        asAt=max(r["at"] for r in rows),
                        note=None,
                    )
                )
        return result

    def stock(self, s, t):
        result = []
        for sec in self.sections(s, t):
            k = sec["kind"][3:]
            for r in sec["rows"]:
                result.append(dict(r, title=LABEL[k] + " · " + r["detail"]))
        return result


def safe(service, s, t, mode):
    ctx = getattr(service, "fuyao", None)
    if ctx is None:
        return []
    try:
        return ctx.sections(s, t) if mode == "sections" else ctx.stock(s, t)
    except Exception:
        logging.getLogger(__name__).debug("Supplement unavailable", exc_info=True)
        return []
