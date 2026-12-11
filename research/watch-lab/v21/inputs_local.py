"""Pinned offline data. Prices in CNY, volume in shares, time = minute END, China."""

import datetime as dt, hashlib, json, sys, math
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LAB = ROOT.parent
B = LAB / "quality" / "baseline"
SRC = ROOT / "source"
TZ = dt.timezone(dt.timedelta(hours=8))
NAMES = {
    "sz002261": "拓维信息",
    "sz000425": "徐工机械",
    "sz000710": "贝瑞基因",
    "sz000596": "古井贡酒",
    "sh600519": "贵州茅台",
    "sh688981": "中芯国际",
    "sz300750": "宁德时代",
}
ORIGINAL = tuple(NAMES)
NAMES.update(
    {
        "sz000977": "浪潮信息",
        "sz300059": "东方财富",
        "sh600036": "招商银行",
        "sz002594": "比亚迪",
        "sh600900": "长江电力",
        "sz300308": "中际旭创",
        "sh601318": "中国平安",
    }
)
DAYS = ["2026-12-" + x for x in ("02", "03", "04", "07", "08", "09", "10", "11")]


def hm(i):
    return f"{i // 60:02}:{i % 60:02}"


GRID = [hm(i) for i in (*range(571, 691), *range(781, 898))]


def checked(test, why):
    if not test:
        raise ValueError(why)


def read(p):
    return json.loads(p.read_bytes())


def digest(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def symbol(c):
    return c[2:] + "." + c[:2].upper()


@dataclass(frozen=True)
class Bar:
    close: float
    volume: int

    def __post_init__(self):
        checked(
            math.isfinite(self.close)
            and self.close > 0
            and self.volume >= 0
            and self.volume == int(self.volume),
            "invalid close/volume",
        )


def sina(c):
    p = SRC / (c + "-sina.bin")
    meta = read(p.with_suffix(".meta.json"))
    checked(
        digest(p) == meta["sha"]
        and "symbol=" + c + "&" in meta["url"]
        and "scale=1&" in meta["url"],
        "snapshot",
    )
    rows = read(p)["result"]["data"]
    res = {}
    for date in DAYS:
        day = [r for r in rows if r["day"][:10] == date]
        checked(
            [r["day"][11:] for r in day] == [k + ":00" for k in GRID + ["15:00"]],
            date + c,
        )
        res[date] = [Bar(float(r["close"]), int(r["volume"])) for r in day[:-1]]
    return res


def tx(c):
    p = B / "raw" / f"{c}.live.json"
    checked(digest(p) == read(B / "sha256.json")[p.name], "Tencent hash")
    raw = read(p)["data"][c]["m1"]
    checked(
        [x[0] for x in raw]
        == [
            "20261211" + k.replace(":", "") for k in GRID + ["14:58", "14:59", "15:00"]
        ],
        "Tencent times",
    )
    unit = 1 if c == "sh688981" else 100
    return [Bar(float(r[2]), round(float(r[5]) * unit)) for r in raw[: len(GRID)]]


def stamp(d, i):
    return int(
        dt.datetime.fromisoformat(d + "T" + GRID[i]).replace(tzinfo=TZ).timestamp()
        * 1000
    )


def export(obj, name):
    (ROOT / name).write_text(
        json.dumps(obj, ensure_ascii=False, indent=1, allow_nan=False), encoding="utf8"
    )
