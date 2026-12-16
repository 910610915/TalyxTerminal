"""Read-only decisions for TALYX modules. All instants are Unix milliseconds."""

import itertools
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from math import isfinite

CN = timezone(timedelta(hours=8))
VERSION = "1.0"


def instant(value):
    """Parse a local trading date or date and time. Refuse ambiguous numeric units."""
    dt = datetime.fromisoformat(value)
    return int((dt if dt.tzinfo else dt.replace(tzinfo=CN)).timestamp() * 1000)


def valid_ms(x):
    return type(x) is int and 100_000_000_000 <= x < 10_000_000_000_000


def valid_num(x):
    return (type(x) is int and abs(x) < 10**308) or (type(x) is float and isfinite(x))


@dataclass(frozen=True)
class Decision:
    issues: tuple[str, ...] = ()
    blocked: frozenset[str] = frozenset()

    def permits(self, *fields):
        return not self.blocked.intersection(fields)

    def __or__(self, other):
        return Decision(
            tuple(dict.fromkeys(self.issues + other.issues)),
            self.blocked | other.blocked,
        )


def issue(code, *fields):
    return Decision((code,), frozenset(fields))


def evidence(published, available, observed, asof):
    """Require evidence of visibility for this exact version. No fallback to a later copy."""
    if not all(map(valid_ms, (published, available, asof))) or available < published:
        return issue("invalid_clock", "information", "simulation")
    if available > asof:
        return issue("future", "information", "simulation")
    if not valid_ms(observed) or observed > asof:
        return issue("unobserved", "information")
    return Decision()


def membership(start, end, known, decision):
    """Inclusive interval, as stored in the research dataset, at the actual decision time."""
    if not all(map(valid_ms, (start, end, known, decision))) or start > end:
        return issue("invalid_membership", "universe")
    if not start <= decision <= end:
        return issue("outside_membership", "universe")
    if known > decision:
        return issue("unknown_at_decision", "universe")
    return Decision()


def bar(open_, high, low, close, volume, close_at, known, asof):
    out = Decision()
    if (
        not all(map(valid_ms, (close_at, known, asof)))
        or known < close_at
        or known > asof
    ):
        out |= issue("unclosed_or_unknown", "price", "ohlc", "volume", "execution")
    return out | candle_fields(open_, high, low, close, volume)


def candle_fields(open_, high, low, close, volume):
    out = Decision()
    if not valid_num(close) or close <= 0:
        out |= issue("bad_close", "price", "ohlc", "execution")
    if (
        not all(map(valid_num, (open_, high, low, close)))
        or not 0 < low <= min(open_, close) <= max(open_, close) <= high
    ):
        out |= issue("bad_range", "ohlc")
    if not valid_num(volume) or volume < 0:
        out |= issue("bad_volume", "volume", "execution")
    elif volume == 0:
        out |= issue("no_trading_proof", "execution")
    return out


def execution(*, tradable, has_price):
    if has_price is not True or tradable is not True:
        return issue("unconfirmed_fill", "execution")
    return Decision()


def check(*, asof, candle=None, index=None, message=None, trade=None):
    """Evaluate only explicitly supplied observations. Unchecked fields have no guarantee.

    A missing optional source cannot block an unrelated calculation. None values
    *within* a supplied observation are checked and reported by the relevant rule.
    """
    if not valid_ms(asof):
        raise ValueError("asof must be epoch milliseconds")
    result = Decision()
    if candle is not None:
        result |= bar(**candle, asof=asof)
    if index is not None:
        result |= membership(**index, decision=asof)
    if message is not None:
        result |= evidence(**message, asof=asof)
    if trade is not None:
        result |= execution(**trade)
    return result


def compare(left, right, *, same_basis, price_tolerance=0.001, volume_tolerance=0.1):
    """Symmetric review thresholds. Differences alone never veto a source."""
    if not same_basis:
        return issue("incompatible_basis", "comparison")
    if not all(valid_num(x) and x >= 0 for x in (price_tolerance, volume_tolerance)):
        raise ValueError("invalid tolerance")
    out = Decision()
    for key, a, b, t in zip(
        ("close", "volume"),
        left,
        right,
        (price_tolerance, volume_tolerance),
        strict=True,
    ):
        if (
            not all(map(valid_num, (a, b)))
            or min(a, b) < 0
            or (key == "close" and min(a, b) == 0)
        ):
            out |= issue("invalid_" + key, "compare_" + key)
        elif abs(a - b) > t * max(a, b):
            out |= issue(key + "_divergence")
    return out


def continuity(times, expected):
    actual = list(times)
    wanted = list(expected)
    if not wanted or wanted != sorted(set(wanted)):
        raise ValueError("expected an ordered, nonempty trading grid")
    counts = Counter(actual)
    return {
        "missing": sorted(set(wanted) - set(actual)),
        "unexpected": sorted(set(actual) - set(wanted)),
        "duplicates": [k for k, v in counts.items() if v > 1],
        "reversed": sum(a > b for a, b in itertools.pairwise(actual)),
    }


def check_reference(sessions, observed, target, expected):
    """Count only days with actual bars. Stop at first match, never repair history."""
    if target not in sessions:
        return {"status": "out_of_scope", "days": 0, "missing": 0, "matched": None}
    days = missing = 0
    for day in sessions[sessions.index(target) :]:
        flag = observed.get(day)
        if flag is None:
            missing += 1
        elif flag == expected:
            return {
                "status": "mismatch" if days else ("unknown" if missing else "match"),
                "days": days,
                "missing": missing,
                "matched": day,
            }
        else:
            days += 1
    return {
        "status": "mismatch" if days else "unknown",
        "days": days,
        "missing": missing,
        "matched": None,
    }



def quote_decision(price, stamp, now):
    if not valid_ms(stamp) or not valid_ms(now) or stamp > now + 3000:
        return issue("invalid_quote_time", "price")
    if not valid_num(price) or price <= 0:
        return issue("invalid_price", "price")
    return Decision()


def minute_rows(rows, observed, duration=60_000):
    """Validate an atomic snapshot. Keep the forming candle for display only."""
    bars = {}
    previous = None
    for row in rows:
        t, o, h, l, c, v = row
        if (not valid_ms(t) or t % duration or t > observed or
                (previous is not None and t <= previous)):
            raise ValueError("Invalid minute timestamp or sequence")
        # The snapshot itself is known at observed. Only closed bars reach rules.
        values = candle_fields(o, h, l, c, v)
        if not values.permits("ohlc", "volume"):
            raise ValueError(", ".join(values.issues))
        bars[t] = row
        previous = t
    if not bars:
        raise ValueError("Empty minute snapshot")
    return bars


def visible_at(row, observed, *, require_date):
    """First provable availability of this exact payload. Preserve subsecond epochs."""
    at = row.get("at")
    if at is None and not require_date:
        at = observed
    released = row.get("availableAt", at)
    if not all(type(v) is int and 0 <= v < 10**13 for v in (observed, at, released)):
        return None
    if released < at:
        return None
    return max(released, observed)


def member_window(member, interval):
    start = max(interval["since"], member.get("effectiveTime", interval["since"]))
    end = min(interval["until"], member.get("effectiveUntil", interval["until"]))
    known = member.get("knownAt", start)
    if type(known) is not int or max(start, known) > end:
        return None
    return max(start, known), end


def frame_issues(frame, *, positive):
    """Batched equivalent of candle checks. Do not import numpy on the live path."""
    import numpy as np
    if not len(frame):
        return {}
    values = frame[["open", "high", "low", "close", "volume"]].to_numpy(dtype=float)
    o, h, l, c, v = values.T
    checks = {
        "非有限价格": ~np.isfinite(values[:, :4]).all(axis=1),
        "高低价范围错误": (l > np.minimum(o, c)) | (h < np.maximum(o, c)),
        "无效成交量": ~np.isfinite(v) | (v < 0),
        "重复时间": frame["time"].duplicated(keep=False).to_numpy(),
        "数据可用时间早于收盘": (frame["knownNs"] < frame["closeNs"]).to_numpy(),
        "收盘时间早于开盘": (frame["closeAt"] < frame["time"]).to_numpy(),
    }
    if positive:
        checks["价格非正"] = (values[:, :4] <= 0).any(axis=1)
    return {key: (len(ids), int(frame["time"].iloc[ids[0]]))
            for key, mask in checks.items() if (ids := np.flatnonzero(mask)).size}


def opening_decision(price, limit, buy, precision):
    if not valid_num(price) or price <= 0:
        return issue("无有效开盘价", "execution")
    if limit is None:
        return Decision()  # sessions without a price band
    edge = float(limit)
    if not isfinite(edge) or edge <= 0:
        return issue("无效涨跌停价", "execution")
    tolerance = .51 * 10**(-precision)
    if (price >= edge - tolerance if buy else price <= edge + tolerance):
        return issue("开盘触及涨停，无法确认买入" if buy else "开盘触及跌停，无法确认卖出", "execution")
    return Decision()
