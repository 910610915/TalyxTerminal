"""A-share intraday conditions. Times on the private panel wire are Unix milliseconds."""
from bisect import bisect_right
from functools import lru_cache
from math import isfinite

from . import calendars
from .common import DAY_NS

DAY = 86_400_000
MINUTE = 60_000
OFFSET = 8 * 3600_000
LABELS = {
    "crossUp": "上穿", "crossDown": "下穿", "above": "价格高于", "below": "价格低于",
    "gain": "日涨幅", "loss": "日跌幅", "rise": "快速上涨", "fall": "快速下跌",
    "volume": "分钟放量", "pullback": "高点回落", "bounce": "低点反弹", "unseal": "涨停打开",
}
BASES = {"prevClose": "昨收", "open": "今开", "start": "启动价", "minutes": "交易分钟前",
         "high": "日内最高价", "low": "日内最低价", "custom": "自定义价"}
LEGACY = {"rise": ("gain", "minutes"), "fall": ("loss", "minutes"),
          "pullback": ("loss", "high"), "bounce": ("gain", "low")}
COOLDOWNS = (0, 1, 3, 5, 10, 30, 60)


def basis(rule):
    return LEGACY[rule["kind"]][1] if rule["kind"] in LEGACY else rule.get("basis", "prevClose")


def needs_bars(rule):
    return rule["kind"] == "volume" or basis(rule) == "minutes"


def midnight(ms):
    return (ms + OFFSET) // DAY * DAY - OFFSET


@lru_cache(maxsize=6)
def minutes(day):
    start = day * 1_000_000
    grid, _ = calendars.bar_grid("XSHG", "1m", start, start + DAY_NS)
    return tuple(int(t) // 1_000_000 for t in grid)


def session(ms):
    grid = minutes(midnight(ms))
    if not grid:
        return "休市"
    if ms < grid[0]:
        return "盘前"
    if ms >= grid[-1] + MINUTE:
        return "已收盘"
    return "交易中" if ms < grid[bisect_right(grid, ms) - 1] + MINUTE else "午休"


def validate(settings, symbol=None):
    if not isinstance(settings, dict) or not isinstance(settings.get("rules"), list):
        raise ValueError("请检查提醒设置")
    rules = settings["rules"]
    if len(rules) > 12 or settings.get("cooldown") not in COOLDOWNS:
        raise ValueError("最多添加 12 条条件，请检查冷却时间")
    result = []
    for rule in rules:
        kind = LEGACY[rule["kind"]][0] if rule["kind"] in LEGACY else rule["kind"]
        value = float(rule["value"]) if kind != "unseal" else 1
        length = rule.get("minutes", 5)
        if kind not in LABELS or not isfinite(value) or not 0 < value <= 1e7 or length not in (1, 3, 5, 10, 15, 30):
            raise ValueError("请填写有效的正数阈值和时间窗口")
        cooldown = rule.get("cooldown", settings["cooldown"])
        if cooldown not in COOLDOWNS:
            raise ValueError("无效的冷却时间")
        cleaned = {"kind": kind, "value": value, "minutes": length, "cooldown": cooldown}
        if kind in ("gain", "loss"):
            base = basis(rule)
            if base not in BASES or (kind, base) in (("gain", "high"), ("loss", "low")):
                raise ValueError("当日最高价只能看回落，最低价只能看反弹")
            cleaned["basis"] = base
            if base == "custom":
                prices = rule.get("prices")
                price = float(prices[symbol] if prices is not None else rule["customPrice"])
                if not isfinite(price) or not 0 < price <= 1e7:
                    raise ValueError("请为每只股票填写有效的自定义价格")
                cleaned["customPrice"] = price
        if any(description(existing) == description(cleaned) for existing in result):
            if symbol is None:
                continue
            raise ValueError("提醒条件重复")
        result.append(cleaned)
    return {"rules": result, "cooldown": settings["cooldown"], "sound": bool(settings.get("sound"))}


def condition(rule, previous, quote, bars):
    """Return None if the reference is missing. Never bridge a missing minute or a trading day."""
    kind, threshold, n = rule["kind"], rule["value"], rule["minutes"]
    price, old = quote["price"], previous["price"]
    if kind == "crossUp":
        return old <= threshold < price
    if kind == "crossDown":
        return old >= threshold > price
    if kind == "above":
        return price > threshold
    if kind == "below":
        return price < threshold
    if kind == "unseal":
        cap = quote.get("limitUp")
        return old >= cap > price if cap and cap > 0 else None
    if needs_bars(rule):
        grid = minutes(midnight(quote["time"]))
        pos = bisect_right(grid, quote["time"]) - 1
        if kind == "volume":
            # Only evaluate completed candles. A forming minute has no comparable final volume.
            end = pos + int(pos >= 0 and quote["time"] >= grid[pos] + MINUTE)
            if end < 6:
                return None
            window = [bars.get(t) for t in grid[end-6:end]]
            if not all(window):
                return None
            avg = sum(row[5] for row in window[:-1]) / 5
            return window[-1][5] >= threshold * avg if avg > 0 else None
        if pos < n or grid[pos-n] not in bars:
            return None
        reference = bars[grid[pos-n]][4]
    elif basis(rule) == "custom":
        reference = rule["customPrice"]
    else:
        reference = quote.get(basis(rule))
    if not reference or not isfinite(reference) or reference <= 0:
        return None
    change = round((price / reference - 1) * 100, 8)
    return change <= -threshold if kind in ("loss", "fall", "pullback") else change >= threshold


def description(rule):
    kind = rule["kind"]
    if kind in ("gain", "loss"):
        base = basis(rule)
        # Retain the event keys of existing rules, including their cooldown after an upgrade.
        if base in ("minutes", "high", "low"):
            kind = next(old for old, pair in LEGACY.items() if pair == (kind, base))
        elif base != "prevClose":
            ref = BASES[base]
            if base == "custom":
                ref += f' {rule["customPrice"]:g} 元'
            direction = "涨幅" if kind == "gain" else "跌幅"
            return f'相对{ref} · {direction} {rule["value"]:g}%'
    prefix = f'{rule["minutes"]} 分钟' if kind in ("rise", "fall") else ""
    unit = "元" if kind in ("crossUp", "crossDown", "above", "below") else "倍" if kind == "volume" else "%"
    return LABELS[kind] if kind == "unseal" else f'{prefix}{LABELS[kind]} {rule["value"]:g}{unit}'
