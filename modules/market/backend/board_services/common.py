"""Shared quote math, market calendar helpers, breadth/treemap builders, and liquidity filters."""

from __future__ import annotations

import math
import re
from datetime import UTC, date, datetime, timedelta
from typing import Any

import numpy as np
from talyx_sdk.i18n import t

from .. import bars, calendars
from ..common import NS, now_ns
from ..sources.tw_industries import is_tw_warrant
from .constants import _MARKET_CALENDAR, _NON_THEME_PATTERNS, _SHANGHAI, NON_THEME_CONCEPTS

_US_WARRANT_NAME_RE = re.compile(r"\b(?:warrants?|rights?|units?)\b", re.IGNORECASE)
_US_WARRANT_TICKER_RE = re.compile(r"^[A-Z]{4,}[WRU]$")
_HK_DERIVATIVE_NAME_RE = re.compile(r"(?:认购|认沽|购|沽|牛|熊|权证|供股权|warrant|cbbc)", re.IGNORECASE)


def is_non_theme_concept(name: str) -> bool:
    """True when an Eastmoney concept name is a non-theme technical/index tag."""
    s = (name or "").strip()
    if not s:
        return True
    if s in NON_THEME_CONCEPTS:
        return True
    return bool(_NON_THEME_PATTERNS.search(s))


def complete_industry_name(truncated: str, full_industries: list[str] | set[str]) -> str:
    """Complete Eastmoney limit-pool 4-character truncated ``hybk`` industry names using the full Eastmoney industry table."""
    raw = (truncated or "").strip()
    if not raw or not full_industries:
        return raw
    if raw in full_industries:
        return raw
    matches = [name for name in full_industries if name.startswith(raw)]
    if not matches:
        return raw
    matches.sort(key=lambda x: (len(x), x))
    return matches[0]


def shanghai_trade_dates(now_epoch_ns: int | None = None) -> tuple[str, str]:
    """Return ``(latest_trade_day, prev_trade_day)`` formatted as ``YYYYMMDD`` strictly in ``Asia/Shanghai``."""
    ns = now_ns() if now_epoch_ns is None else now_epoch_ns
    sh_now = datetime.fromtimestamp(ns / NS, tz=UTC).astimezone(_SHANGHAI)
    sh_today = sh_now.date()
    try:
        sess = calendars.sessions("XSHG", sh_today - timedelta(days=20), sh_today)
        days: list[date] = []
        for s in sess.get("sessions") or []:
            d = datetime.fromtimestamp(int(s["open"]) / NS, tz=UTC).astimezone(_SHANGHAI).date()
            if d <= sh_today and (not days or days[-1] != d):
                days.append(d)
        if len(days) >= 2:
            if days[-1] == sh_today and (sh_now.hour, sh_now.minute) < (9, 15) and len(days) >= 3:
                return days[-2].strftime("%Y%m%d"), days[-3].strftime("%Y%m%d")
            return days[-1].strftime("%Y%m%d"), days[-2].strftime("%Y%m%d")
    except (ValueError, KeyError, RuntimeError):
        pass
    cur = sh_today
    if (sh_now.hour, sh_now.minute) < (9, 15):
        cur -= timedelta(days=1)
    while cur.weekday() >= 5:
        cur -= timedelta(days=1)
    prev = cur - timedelta(days=1)
    while prev.weekday() >= 5:
        prev -= timedelta(days=1)
    return cur.strftime("%Y%m%d"), prev.strftime("%Y%m%d")


def market_is_open(market: str) -> bool:
    """Return True when the calendar for ``market`` has an active trading session now."""
    cal = _MARKET_CALENDAR.get(market, "24_7")
    if calendars.canonical(cal) == calendars.CONTINUOUS:
        return True
    now = now_ns()
    today = datetime.fromtimestamp(now // NS, UTC).date()
    try:
        sess = calendars.sessions(cal, today - timedelta(days=1), today + timedelta(days=1))
        return any(int(s["open"]) <= now <= int(s["close"]) for s in sess.get("sessions") or [])
    except (ValueError, KeyError, RuntimeError):
        return True


def is_market_closed(rec: dict[str, Any]) -> bool:
    """Return True when ``rec['calendarId']`` is outside an active trading session."""
    cal = str(rec.get("calendarId") or "24_7")
    if calendars.canonical(cal) == calendars.CONTINUOUS:
        return False
    now = now_ns()
    today = datetime.fromtimestamp(now // NS, UTC).date()
    try:
        sess = calendars.sessions(cal, today - timedelta(days=1), today + timedelta(days=1))
        return not any(int(s["open"]) <= now <= int(s["close"]) for s in sess.get("sessions") or [])
    except (ValueError, KeyError, RuntimeError):
        return False


def market_code_for_venue(venue: str) -> str:
    v = (venue or "").strip()
    vu = v.upper()
    if vu in ("CN", "HK", "US", "TW", "FX"):
        return vu
    if v.lower().startswith("mt5:"):
        return "FX"
    return "CR"


def annualized_volatility_pct(
    closes: list[float] | np.ndarray,
    *,
    is_crypto: bool = False,
    window: int = 20,
) -> float | None:
    """Compute annualized close-to-close volatility (%) using 365d for 24/7 crypto and 252d for equities/FX."""
    arr = np.asarray(closes, dtype=np.float64)
    arr = arr[np.isfinite(arr) & (arr > 0)]
    if len(arr) < 5:
        return None
    tail = arr[-(window + 1):]
    rets = np.log(tail[1:] / tail[:-1])
    rets = rets[np.isfinite(rets)]
    if len(rets) < 4:
        return None
    std = float(np.std(rets, ddof=1))
    if not math.isfinite(std):
        return None
    ann = 365.0 if is_crypto else 252.0
    return round(std * math.sqrt(ann) * 100.0, 2)


def compute_adjusted_metrics(
    closes: list[float] | np.ndarray,
    times_ns: list[int] | np.ndarray | None = None,
    *,
    adj_closes: list[float] | np.ndarray | None = None,
    is_crypto: bool = False,
    vol_window: int = 20,
) -> dict[str, Any]:
    """Unified multi-period return & volatility calculation across board, watchlists, and detail."""
    raw_arr = np.asarray(closes, dtype=np.float64)
    if adj_closes is not None:
        adj_arr = np.asarray(adj_closes, dtype=np.float64)
        mask = np.isfinite(raw_arr) & (raw_arr > 0) & np.isfinite(adj_arr) & (adj_arr > 0)
    else:
        adj_arr = raw_arr
        mask = np.isfinite(raw_arr) & (raw_arr > 0)
    if not mask.any():
        return {}
    r_c = raw_arr[mask]
    a_c = adj_arr[mask]
    t_c = (
        np.asarray(times_ns, dtype=np.int64)[mask]
        if (times_ns is not None and len(times_ns) == len(raw_arr))
        else None
    )

    last_raw = float(r_c[-1])
    last_adj = float(a_c[-1])
    out: dict[str, Any] = {
        "last": last_raw,
        "dailySpark": [round(float(x), 6 if x < 1 else 4) for x in a_c[-60:].tolist()],
    }
    if len(a_c) >= 2 and a_c[-2] > 0:
        prev_adj = float(a_c[-2])
        # Map adjusted prior close into ``last_raw``'s price space so ``prev``, ``chg``, and ``pct``
        # stay mutually consistent on ex-dividend and split days (where ``prev_raw != prev_adj``).
        prev_equiv = round(last_raw * (prev_adj / last_adj), 6) if last_adj > 0 else float(r_c[-2])
        out["prev"] = prev_equiv
        out["pct"] = round((last_adj / prev_adj - 1.0) * 100.0, 2)
        out["chg"] = round(last_raw - prev_equiv, 6)

    def _ret_back(bars_back: int) -> float | None:
        if len(a_c) > bars_back:
            base_px = float(a_c[-(bars_back + 1)])
            if base_px > 0:
                return round((last_adj / base_px - 1.0) * 100.0, 2)
        return None

    b1m = 30 if is_crypto else 21
    b3m = 90 if is_crypto else 63
    b1y = 365 if is_crypto else 250
    out["p5"] = _ret_back(5)
    out["p1m"] = _ret_back(b1m)
    out["p3m"] = _ret_back(b3m)
    p1y = _ret_back(b1y)
    if p1y is None and len(a_c) >= (340 if is_crypto else 235):
        base_px = float(a_c[0])
        if base_px > 0:
            p1y = round((last_adj / base_px - 1.0) * 100.0, 2)
    out["p1y"] = p1y

    if t_c is not None and len(t_c) == len(a_c):
        cur_year = datetime.fromtimestamp(now_ns() // NS, UTC).year
        ytd_start_ns = int(datetime(cur_year, 1, 1, tzinfo=UTC).timestamp()) * NS
        pre_ytd = a_c[t_c < ytd_start_ns]
        if len(pre_ytd) and pre_ytd[-1] > 0:
            out["ytd"] = round((last_adj / float(pre_ytd[-1]) - 1.0) * 100.0, 2)
        elif len(a_c) >= 2 and a_c[0] > 0:
            out["ytd"] = round((last_adj / float(a_c[0]) - 1.0) * 100.0, 2)

    vol = annualized_volatility_pct(a_c, is_crypto=is_crypto, window=vol_window)
    if vol is not None:
        out["volatility"] = vol
    return out


def adjusted_daily_closes(actions: Any, rec: dict[str, Any], daily_key: Any, cols: dict[str, np.ndarray]) -> np.ndarray:
    """Return split+dividend adjusted closes (latest anchor) for equities/funds; raw closes otherwise."""
    closes = np.asarray(cols["close"], dtype=np.float64)
    if rec.get("identityVersion") == 1:
        return closes
    ac = rec.get("assetClass")
    if ac not in ("equity", "fund", None):
        return closes
    if not len(closes) or "time" not in cols or not len(cols["time"]):
        return closes
    cal = str(rec.get("calendarId") or "24_7")
    ev_t, ev_r, ev_d = actions.factors(
        rec["instrumentId"], daily_key, cal, int(cols["time"][0]), None
    )
    if not len(ev_t):
        return closes
    p_mult, _ = bars.multipliers(cols["time"], ev_t, ev_r, ev_d, "split_dividend", "latest")
    return bars.round_adjusted(closes * p_mult)


def _opt_int(value: Any, default: int | None = None) -> int | None:
    if value in (None, "", "-", "--", "N/A", "n/a"):
        return default
    try:
        return int(float(value))
    except (ValueError, TypeError):
        return default


def _fmt_hhmm(raw_int: Any) -> str:
    v = _opt_int(raw_int)
    if v is None:
        return ""
    s = str(v).zfill(6)
    return f"{s[:2]}:{s[2:4]}"


def _opt_float(value: Any) -> float | None:
    if value in (None, "", "-", "--", "N/A", "n/a"):
        return None
    try:
        v = float(value)
        return v if v == v else None
    except (ValueError, TypeError):
        return None


def x_val(v: Any) -> float:
    try:
        return float(v) if v is not None else 0.0
    except (ValueError, TypeError):
        return 0.0


def _to_yahoo_symbol(symbol: str, market: str | None = None) -> str | None:
    s = symbol.strip()
    if not s or ":" in s:
        return None
    upper = s.upper()
    if upper == "DX-Y.NYB":
        return "DX-Y.NYB"
    if upper == "^TPEX":
        return None  # Yahoo does not carry Taiwan TPEx index
    if upper == "^TWII":
        return "^TWII"
    if upper.endswith((".TW", ".TWO")):
        return upper
    if s.endswith(".SH"):
        return f"{s[:-3]}.SS"
    if s.endswith(".SZ"):
        return s
    if s.endswith(".BJ"):
        return None  # Yahoo does not carry BSE indices cleanly
    if s.endswith(".HK"):
        code = s[:-3].lstrip("0") or "0"
        return f"{code.zfill(4)}.HK"
    if s.startswith("^") or s.endswith(("=X", "=F")):
        return s
    if (market or "").upper() in ("US", ""):
        return s.replace(".", "-")
    return None


def overlay_tencent_with_spark_guard(entry: dict[str, Any], tc: dict[str, Any]) -> None:
    """Apply authoritative Tencent live quote and drop contradictory Yahoo sparklines."""
    if tc.get("last") is not None:
        entry["last"] = tc["last"]
    if tc.get("prevClose") is not None:
        entry["prev"] = tc["prevClose"]
    tc_pct = tc.get("changePct")
    if tc_pct is not None:
        entry["pct"] = tc_pct
    elif entry.get("last") is not None and entry.get("prev") and entry["prev"] > 0:
        entry["pct"] = round((entry["last"] / entry["prev"] - 1.0) * 100.0, 2)
    for skey in ("intradaySpark", "spark"):
        spark_pts = entry.get(skey) or []
        if spark_pts and entry.get("last") is not None and entry.get("prev") and entry["prev"] > 0:
            sp_last = spark_pts[-1]
            rel_diff = abs(sp_last - entry["last"]) / max(abs(entry["last"]), 1e-6)
            sp_dir = sp_last - entry["prev"]
            tc_dir = entry["last"] - entry["prev"]
            if rel_diff > 0.005 or (abs(tc_dir) > 1e-6 and sp_dir * tc_dir < 0):
                entry[skey] = []


def compute_breadth_buckets(
    pcts: list[float], *, ten_pct_limits: bool = False, cn_limits: bool | None = None
) -> dict[str, Any]:
    """Build market breadth stats & histogram buckets from a list of daily percentage changes."""
    use_ten_pct = ten_pct_limits if cn_limits is None else bool(cn_limits)
    up = sum(1 for p in pcts if p > 0.005)
    down = sum(1 for p in pcts if p < -0.005)
    flat = len(pcts) - up - down
    if use_ten_pct:
        edges_v = [-9.5, -7.0, -5.0, -3.0, -1.0, -0.005, 0.005, 1.0, 3.0, 5.0, 7.0, 9.5]
        edges = ["", "−7", "−5", "−3", "−1", "", "", "+1", "+3", "+5", "+7", ""]
        flat_idx = 6
    else:
        edges_v = [-5.0, -3.0, -1.5, -0.005, 0.005, 1.5, 3.0, 5.0]
        edges = ["−5", "−3", "−1.5", "", "", "+1.5", "+3", "+5"]
        flat_idx = 4
    counts = [0] * (len(edges_v) + 1)
    for p in pcts:
        placed = False
        for idx, e in enumerate(edges_v):
            if p < e:
                counts[idx] += 1
                placed = True
                break
        if not placed:
            counts[-1] += 1
    buckets = [{"n": c, **({"flat": True} if i == flat_idx else {})} for i, c in enumerate(counts)]
    return {"total": len(pcts), "up": up, "flat": flat, "down": down, "buckets": buckets, "edges": edges}


def filter_liquid_us_movers(
    items: list[dict[str, Any]], *, min_price: float = 1.0, min_turnover: float = 1_000_000.0
) -> list[dict[str, Any]]:
    """Filter out penny stocks, micro-volume OTC names, and warrants from US gainers/losers."""
    out: list[dict[str, Any]] = []
    for it in items:
        last = it.get("last")
        to = it.get("turnover") or 0.0
        if last is None or last < min_price or to < min_turnover:
            continue
        sym = str(it.get("symbol") or it.get("code") or "").upper()
        name = str(it.get("name") or "")
        if _US_WARRANT_NAME_RE.search(name):
            continue
        if len(sym) >= 5 and _US_WARRANT_TICKER_RE.match(sym) and (it.get("cap") or 0.0) < 500_000_000:
            continue
        out.append(it)
    return out


def filter_liquid_hk_movers(
    items: list[dict[str, Any]], *, min_price: float = 0.5, min_turnover: float = 1_000_000.0
) -> list[dict[str, Any]]:
    """Filter out HKEX structured warrants/CBBCs and illiquid penny stocks from HK gainers/losers."""
    out: list[dict[str, Any]] = []
    for it in items:
        last = it.get("last")
        to = it.get("turnover") or 0.0
        if last is None or last < min_price or to < min_turnover:
            continue
        code = str(it.get("code") or it.get("symbol") or "").split(".", 1)[0]
        if code.isdigit():
            num_code = int(code)
            if 10000 <= num_code <= 29999 or 50000 <= num_code <= 69999:
                continue
        name = str(it.get("name") or "")
        if _HK_DERIVATIVE_NAME_RE.search(name):
            continue
        out.append(it)
    return out


def filter_liquid_tw_movers(
    items: list[dict[str, Any]], *, min_price: float = 5.0, min_turnover: float = 5_000_000.0
) -> list[dict[str, Any]]:
    """Filter out Taiwan warrants/CBBCs, indices, and illiquid micro-turnover names from TW movers."""
    out: list[dict[str, Any]] = []
    for it in items:
        if it.get("assetClass") == "index":
            continue
        last = it.get("last")
        to = it.get("turnover") or 0.0
        if last is None or last < min_price or to < min_turnover:
            continue
        code = str(it.get("code") or it.get("symbol") or "").strip()
        if not code or is_tw_warrant(code):
            continue
        out.append(it)
    return out


def _build_map_groups(
    items: list[dict[str, Any]],
    *,
    weight_key: str,
    market: str,
    is_crypto: bool,
    area_power: float = 1.0,
    localize_default: bool = True,
) -> list[dict[str, Any]]:
    """Group items into treemap sectors with optional nonlinear area compression (e.g. ``area_power=0.65``)."""
    by_grp: dict[str, list[dict[str, Any]]] = {}
    default_grp = (t("Equities") if not is_crypto else t("Other")) if localize_default else ("Equities" if not is_crypto else "Other")
    for it in items:
        if it.get("last") is None:
            continue
        raw_w = it.get(weight_key)
        if weight_key == "cap" and is_crypto:
            if raw_w is None or raw_w <= 0:
                continue
        else:
            raw_w = raw_w if (raw_w is not None and raw_w > 0) else it.get("turnover")
            if raw_w is None or raw_w <= 0:
                continue
        grp = it.get("industry") or default_grp
        by_grp.setdefault(grp, []).append({**it, "_raw_w": float(raw_w)})

    groups_out: list[dict[str, Any]] = []
    for gname, members in by_grp.items():
        members.sort(key=lambda x: -x["_raw_w"])
        top_members = members[:25]
        tot_raw = sum(m["_raw_w"] for m in top_members)
        if tot_raw <= 0:
            continue
        w_pct = sum((m.get("pct") or 0.0) * m["_raw_w"] for m in top_members) / max(tot_raw, 1.0)
        stocks = []
        tot_area = 0.0
        for m in top_members:
            area_w = (m["_raw_w"] ** area_power) if area_power != 1.0 else m["_raw_w"]
            tot_area += area_w
            stocks.append({
                "name": m["name"] if market in ("a-shares", "tw") else (m.get("base") or m["symbol"]),
                "code": m["symbol"],
                "instrumentId": m.get("instrumentId"),
                "cap": area_w,
                "rawCap": m["_raw_w"],
                "pct": m.get("pct") or 0.0,
            })
        groups_out.append({
            "name": gname,
            "cap": tot_area,
            "rawCap": tot_raw,
            "pct": round(w_pct, 2),
            "stocks": stocks,
        })
    groups_out.sort(key=lambda g: -g["cap"])
    return groups_out[:24]
