"""MT5 timezone conversion, DST fold disambiguation, capability parsing, and maxbars helpers.

Extracted from ``sources/mt5.py`` so pure timezone/spec/tick calculations stay decoupled
from subprocess IPC and live streaming loops.
"""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
from talyx_sdk.i18n import t

from vocabulary.identity import timeframe_nanoseconds

from ..common import DAY_NS, NS, MarketError, now_ns

TICK_FLAG_LAST = 0x08
TICK_FLAG_VOLUME = 0x10
TICK_FLAG_BUY = 0x20
TICK_FLAG_SELL = 0x40

MS = 1_000_000
_NY = ZoneInfo("America/New_York")
_ATHENS = ZoneInfo("Europe/Athens")

# All 13 timeframes supported by mt5_worker.py (M1/M2/M3/M5/M15/M30/H1/H2/H4/H6/H8/H12/D1).
_TIMEFRAMES = ("1m", "2m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "8h", "12h", "1d")
MT5_HISTORY_PAGE_BARS = 2_000
MT5_CHUNK_BARS = 1_000
MT5_TICK_CHUNK_NS = 6 * 3600 * NS


def spread_points_to_price_diff(spread_points: np.ndarray | float, point: float | None):
    """Convert MT5 integer spread points into price-difference float64 (``points * point``)."""
    if point is None or not math.isfinite(point) or point <= 0.0:
        if isinstance(spread_points, np.ndarray):
            return np.full(len(spread_points), np.nan, dtype=np.float64)
        return math.nan
    dec = max(2, int(round(-math.log10(point))) + 2) if point < 1.0 else 4
    if isinstance(spread_points, np.ndarray):
        return np.round(spread_points.astype(np.float64) * point, dec)
    return round(float(spread_points) * point, dec)

# Preset timezone rules selectable when auto-inference is ambiguous.
TZ_CHOICES = ("auto", "eu", "ny17", "utc", *(f"fixed:{h}" for h in range(-12, 15)))

_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=UTC)
_EPOCH_NAIVE = datetime(1970, 1, 1)
_FLOOR_2010_NS = int(datetime(2010, 1, 1, tzinfo=UTC).timestamp()) * NS


def _rule_label(rule: str | None) -> str | None:
    if not rule:
        return None
    if rule == "ny17":
        return t("UTC+2, +3 in summer — New York close")
    if rule == "eu":
        return t("UTC+2, +3 in summer — European dates")
    if rule == "utc" or rule == "fixed:0":
        return "UTC"
    if rule.startswith("fixed:"):
        hours = int(rule.split(":", 1)[1])
        sign = "+" if hours > 0 else "−"
        return "UTC" if hours == 0 else f"UTC{sign}{abs(hours)}"
    return rule


def _dt_to_epoch_sec(dt: datetime) -> int:
    return int((dt - _EPOCH_UTC).total_seconds())


def server_to_utc_sec(server_sec: int, rule: str, *, fold: int = 0) -> int:
    """Convert MT5 server-time epoch seconds (packed as fake UTC) to real UTC epoch seconds.

    ``fold`` (0 or 1) disambiguates repeated local wall-clock hours during autumn DST fall-back.
    """
    if rule == "utc" or rule == "fixed:0":
        return int(server_sec)
    if rule.startswith("fixed:"):
        hours = int(rule.split(":", 1)[1])
        return int(server_sec) - hours * 3600
    naive = _EPOCH_NAIVE + timedelta(seconds=int(server_sec))
    if rule == "eu":
        return _dt_to_epoch_sec(naive.replace(tzinfo=_ATHENS, fold=fold).astimezone(UTC))
    if rule == "ny17":
        # NY 17:00 == Server 00:00 (next calendar day) => server wall clock is NY + 7h.
        ny_wall = naive - timedelta(hours=7)
        return _dt_to_epoch_sec(ny_wall.replace(tzinfo=_NY, fold=fold).astimezone(UTC))
    raise MarketError("invalid_input", t("Unknown MT5 timezone rule {rule}", rule=rule), source_id="mt5")


def utc_to_server_sec(utc_sec: int, rule: str) -> int:
    """Convert real UTC epoch seconds to MT5 server-time epoch seconds (packed as fake UTC)."""
    if rule == "utc" or rule == "fixed:0":
        return int(utc_sec)
    if rule.startswith("fixed:"):
        hours = int(rule.split(":", 1)[1])
        return int(utc_sec) + hours * 3600
    dt_utc = _EPOCH_UTC + timedelta(seconds=int(utc_sec))
    if rule == "eu":
        local = dt_utc.astimezone(_ATHENS).replace(tzinfo=UTC)
        return _dt_to_epoch_sec(local)
    if rule == "ny17":
        ny = dt_utc.astimezone(_NY).replace(tzinfo=None) + timedelta(hours=7)
        return _dt_to_epoch_sec(ny.replace(tzinfo=UTC))
    raise MarketError("invalid_input", t("Unknown MT5 timezone rule {rule}", rule=rule), source_id="mt5")


def server_to_utc_ns_array(server_ms: np.ndarray, rule: str) -> np.ndarray:
    """Vectorized conversion of MT5 server epoch milliseconds to real UTC epoch nanoseconds.

    Disambiguates autumn DST fall-back repeated hours using ``fold=1`` whenever chronological
    server timestamps repeat or step backward inside an ambiguous hour.
    """
    if len(server_ms) == 0:
        return np.empty(0, dtype=np.int64)
    if rule == "utc" or rule == "fixed:0":
        return server_ms.astype(np.int64) * MS
    if rule.startswith("fixed:"):
        hours = int(rule.split(":", 1)[1])
        return (server_ms.astype(np.int64) - hours * 3600 * 1000) * MS
    secs = server_ms // 1000
    rem_ms = server_ms % 1000
    hours_bucket = secs // 3600
    unique_hours, inverse = np.unique(hours_bucket, return_inverse=True)
    utc_hours_f0 = np.asarray([server_to_utc_sec(int(h) * 3600, rule, fold=0) for h in unique_hours], dtype=np.int64)
    utc_hours_f1 = np.asarray([server_to_utc_sec(int(h) * 3600, rule, fold=1) for h in unique_hours], dtype=np.int64)
    in_hour = secs - hours_bucket * 3600
    real_secs = utc_hours_f0[inverse] + in_hour
    real_ns = real_secs * NS + rem_ms * MS
    ambiguous_unique = utc_hours_f0 != utc_hours_f1
    if not ambiguous_unique.any():
        return real_ns
    # Disambiguate autumn DST fall-back elements sequentially while preserving O(N) speed.
    ambig_hours = {int(unique_hours[i]): (int(utc_hours_f0[i]), int(utc_hours_f1[i])) for i in np.flatnonzero(ambiguous_unique)}
    out = real_ns.copy()
    prev_utc: int | None = None
    in_second_fold_hour: int | None = None
    for idx in range(len(out)):
        hb = int(hours_bucket[idx])
        pair = ambig_hours.get(hb)
        if pair is None:
            in_second_fold_hour = None
            prev_utc = int(out[idx])
            continue
        f0_sec, f1_sec = pair
        cand_f0 = (f0_sec + int(in_hour[idx])) * NS + int(rem_ms[idx]) * MS
        cand_f1 = (f1_sec + int(in_hour[idx])) * NS + int(rem_ms[idx]) * MS
        if in_second_fold_hour == hb or (prev_utc is not None and cand_f0 < prev_utc):
            in_second_fold_hour = hb
            out[idx] = cand_f1
            prev_utc = cand_f1
        else:
            out[idx] = cand_f0
            prev_utc = cand_f0
    return out


def parse_mt5_trade_ticks(res: dict[str, Any], rule: str, start: int, stop: int) -> dict[str, np.ndarray]:
    """Convert MT5 ``COPY_TICKS_TRADE`` worker reply (JSON lists or Parquet arrays) into ``{time, price, size, side}``."""
    t_msc = res.get("time_msc")
    if t_msc is None or len(t_msc) == 0:
        return {}
    server_ms = np.asarray(t_msc, dtype=np.int64)
    times = server_to_utc_ns_array(server_ms, rule)
    raw_last = res.get("last")
    raw_vol = res.get("volume")
    raw_flags = res.get("flags")
    prices = np.asarray(raw_last if raw_last is not None else (), dtype=np.float64)
    sizes = np.asarray(raw_vol if raw_vol is not None else (), dtype=np.float64)
    flags = np.asarray(raw_flags if raw_flags is not None else (), dtype=np.int32)
    buy_mask = (flags & TICK_FLAG_BUY) != 0
    sell_mask = (flags & TICK_FLAG_SELL) != 0
    sides = np.where(buy_mask & ~sell_mask, 1, np.where(sell_mask & ~buy_mask, -1, 0)).astype(np.int8)
    mask = (times >= start) & (times < stop) & (prices > 0) & (sizes > 0)
    if not mask.any():
        return {}
    cols = {
        "time": times[mask],
        "price": prices[mask],
        "size": sizes[mask],
        "side": sides[mask],
    }
    order = np.argsort(cols["time"], kind="mergesort")
    return {k: v[order] for k, v in cols.items()}


def infer_server_timezone(
    h1_rows: list[list[float]],
    *,
    ghost_max_volume: float = 5.0,
    now_utc_sec: int | None = None,
) -> dict[str, Any]:
    """Infer MT5 broker server timezone rule from H1 bars, filtering Friday trailing low-volume ghost bars."""
    if not h1_rows:
        return {"rule": None, "inferred": False, "candidates": [], "fridays": 0}
    max_ts = max(int(item[0]) for item in h1_rows)
    latest_day = datetime.fromtimestamp(max_ts, tz=UTC).date().isoformat()
    today_utc = datetime.fromtimestamp(
        int(now_utc_sec if now_utc_sec is not None else now_ns() // NS), tz=UTC
    ).date().isoformat()

    by_friday: dict[str, list[tuple[int, float]]] = defaultdict(list)
    for item in h1_rows:
        ts_sec = int(item[0])
        tick_vol = float(item[5]) if len(item) > 5 else 0.0
        dt = datetime.fromtimestamp(ts_sec, tz=UTC)
        if dt.weekday() == 4:  # Friday in server time
            by_friday[dt.date().isoformat()].append((ts_sec, tick_vol))

    full_fridays: list[tuple[str, list[tuple[int, float]]]] = []
    short_fridays: list[tuple[str, list[tuple[int, float]]]] = []
    for day_str, day_bars in by_friday.items():
        day_bars.sort(key=lambda pair: pair[0])
        if day_str == latest_day and (len(day_bars) < 22 or day_str >= today_utc):
            continue
        if len(day_bars) >= 18:
            full_fridays.append((day_str, day_bars))
        else:
            short_fridays.append((day_str, day_bars))

    selected_fridays = full_fridays if len(full_fridays) >= 4 else (full_fridays + short_fridays)
    friday_closes: list[int] = []
    for _day_str, day_bars in selected_fridays:
        real_bars = list(day_bars)
        while real_bars and real_bars[-1][1] <= ghost_max_volume and len(real_bars) > 1:
            real_bars.pop()
        if real_bars:
            friday_closes.append(real_bars[-1][0] + 3600)

    if len(friday_closes) < 4:
        return {"rule": None, "inferred": False, "candidates": [], "fridays": len(friday_closes)}

    candidates = ("eu", "ny17", "utc", "fixed:2", "fixed:3", "fixed:1", "fixed:-5")
    scores: dict[str, float] = {}
    for rule in candidates:
        hits = 0
        for close_sec in friday_closes:
            utc_sec = server_to_utc_sec(close_sec, rule)
            ny_dt = datetime.fromtimestamp(utc_sec, tz=UTC).astimezone(_NY)
            if ny_dt.weekday() == 4 and ny_dt.hour == 17 and ny_dt.minute == 0:
                hits += 1
        scores[rule] = hits / len(friday_closes)

    best_score = max(scores.values())
    if best_score < 0.85:
        return {"rule": None, "inferred": False, "candidates": [], "fridays": len(friday_closes)}
    winners = [rule for rule, sc in scores.items() if sc >= best_score - 1e-9]
    if len(winners) == 1:
        return {"rule": winners[0], "inferred": True, "candidates": winners, "fridays": len(friday_closes)}
    return {"rule": None, "inferred": False, "candidates": winners, "fridays": len(friday_closes)}


def calendar_spec_for_rule(rule: str) -> tuple[str, str | None]:
    """Return ``(timezone, day_start)`` for registering an MT5 server calendar."""
    if rule == "eu":
        return "Europe/Athens", None
    if rule == "ny17":
        return "America/New_York", "17:00"
    if rule == "utc" or rule == "fixed:0":
        return "UTC", None
    if rule.startswith("fixed:"):
        hours = int(rule.split(":", 1)[1])
        sign = "-" if hours > 0 else "+"
        return f"Etc/GMT{sign}{abs(hours)}", None
    return "America/New_York", "17:00"


def infer_asset_class(name: str, path: str) -> str:
    low_path = path.lower()
    upper_name = name.upper()
    if any(tok in low_path for tok in ("metal", "gold", "silver")) or upper_name.startswith(("XAU", "XAG", "XPT", "XPD")):
        return "precious_metal"
    if any(tok in low_path for tok in ("crypto", "coin", "btc", "eth")) or upper_name.startswith(("BTC", "ETH")):
        return "crypto"
    if any(tok in low_path for tok in ("indic", "index", "cfd\\ind")):
        return "index"
    if any(tok in low_path for tok in ("energ", "oil", "commod", "agric")):
        return "commodity"
    if any(tok in low_path for tok in ("stock", "equit", "share")):
        return "equity"
    return "fx"


def symbol_to_cfd_material(
    raw: dict[str, Any],
    observed_at: str,
    *,
    timezone: str | None = None,
    day_start: str | None = None,
    account_currency: str | None = None,
) -> dict[str, Any]:
    """Convert raw MT5 symbol info dict into ``CfdExecutionMaterial`` wire dict."""
    def _dec(val: float | int) -> str:
        return np.format_float_positional(float(val), trim="-")

    digits = int(raw.get("digits") or 0)
    point = float(raw.get("point") or (10.0 ** -digits if digits else 0.01))
    tick_size = float(raw.get("tickSize") or point)
    chart_mode = "last" if int(raw.get("chartMode") or 0) == 1 else "bid"
    tick_value_ccy = raw.get("tickValueCurrency") or account_currency or None
    return {
        "contractSize": _dec(raw.get("contractSize") or 1.0),
        "point": _dec(point),
        "digits": digits,
        "tickSize": _dec(tick_size),
        "tickValue": _dec(raw["tickValue"]) if raw.get("tickValue") else None,
        "tickValueCurrency": str(tick_value_ccy) if tick_value_ccy else None,
        "volumeMin": _dec(raw.get("volumeMin") or 0.01),
        "volumeStep": _dec(raw.get("volumeStep") or 0.01),
        "volumeMax": _dec(raw.get("volumeMax") or 100.0),
        "currencyBase": raw.get("currencyBase") or None,
        "currencyProfit": raw.get("currencyProfit") or None,
        "currencyMargin": raw.get("currencyMargin") or None,
        "calcMode": int(raw.get("calcMode") or 0),
        "swapMode": int(raw.get("swapMode") or 0),
        "swapLong": _dec(raw.get("swapLong") or 0.0),
        "swapShort": _dec(raw.get("swapShort") or 0.0),
        "swapRollover3Days": int(raw["swapRollover3Days"]) if raw.get("swapRollover3Days") is not None else 3,
        "marginRate": None,
        "marginRates": None,
        "marginInitial": _dec(raw["marginInitial"]) if raw.get("marginInitial") else None,
        "marginMaintenance": _dec(raw["marginMaintenance"]) if raw.get("marginMaintenance") else None,
        "marginHedged": _dec(raw["marginHedged"]) if raw.get("marginHedged") is not None else None,
        "spread": int(raw.get("spread") or 0),
        "spreadFloat": bool(raw.get("spreadFloat", True)),
        "stopsLevel": int(raw.get("stopsLevel") or 0),
        "chartMode": chart_mode,
        "tradeMode": int(raw.get("tradeMode") or 0),
        "timezone": timezone,
        "dayStart": day_start,
        "observedAt": observed_at,
    }


def _maxbars_horizon_ns(now: int, maxbars: int, step: int, rule: str, *, skip_weekends: bool = True) -> int:
    """Earliest UTC ns still within MT5's ``maxbars`` window, skipping closed weekends for 24/5 symbols."""
    if not skip_weekends or maxbars <= 0 or step <= 0:
        return max(0, now - maxbars * step)
    srv_now = max(0, utc_to_server_sec(max(now, 0) // NS, rule))
    dt_srv = _EPOCH_UTC + timedelta(seconds=srv_now)
    wd = dt_srv.weekday()
    week_start = srv_now - (wd * 86400 + dt_srv.hour * 3600 + dt_srv.minute * 60 + dt_srv.second)
    trading_week_sec = 5 * 86400
    in_week = trading_week_sec if wd >= 5 else (srv_now - week_start)
    need_sec = (maxbars * step) // NS
    if need_sec <= in_week:
        srv_horizon = week_start + (in_week - need_sec)
    else:
        rem = need_sec - in_week
        full_weeks, tail = divmod(rem, trading_week_sec)
        if tail == 0:
            srv_horizon = week_start - full_weeks * 7 * 86400
        else:
            srv_horizon = week_start - (full_weeks + 1) * 7 * 86400 + (trading_week_sec - tail)
    srv_horizon = max(0, srv_horizon)
    return max(0, server_to_utc_sec(srv_horizon, rule) * NS)


def mt5_periods_for_maxbars(
    maxbars: int,
    bar_rows: int,
    rule: str,
    *,
    now: int | None = None,
) -> list[tuple[str, str, int]]:
    """Compute realistic per-timeframe MT5 bar depths bounded by ``maxbars`` (not static 2010 for 1m)."""
    clock_now = now_ns() if now is None else now
    out: list[tuple[str, str, int]] = []
    for tf in _TIMEFRAMES:
        step = timeframe_nanoseconds(tf) or DAY_NS
        if maxbars >= 10_000_000:
            depth = "2010-01-01"
        else:
            horizon = _maxbars_horizon_ns(clock_now, maxbars, step, rule, skip_weekends=True)
            clamped = max(horizon, _FLOOR_2010_NS)
            depth = datetime.fromtimestamp(clamped // NS, UTC).date().isoformat()
        out.append((tf, depth, bar_rows))
    return out


def mt5_server_has_real_trades(specs_doc: dict[str, Any] | None) -> bool:
    """True only when at least one cached symbol on the connected MT5 server uses ``chartMode == 1``."""
    if not specs_doc:
        return False
    symbols = specs_doc.get("symbols") or {}
    return any(int(raw.get("chartMode") or 0) == 1 for raw in symbols.values() if isinstance(raw, dict))


def mt5_uses_24_5_gap_calendar(instrument: dict[str, Any]) -> bool:
    """True only for MT5 FX and 24/7 crypto symbols whose bar grid matches the registered calendar.

    Non-FX MT5 CFDs (gold/silver with daily maintenance breaks, equity/index/commodity CFDs with
    broker-specific session hours) must not run 24/5 FX gap detection across regular closures.
    """
    venue = str(instrument.get("venueId") or "").lower()
    if not venue.startswith("mt5:"):
        return True
    return str(instrument.get("assetClass") or "").lower() in ("fx", "crypto")


def _is_weekend_window(start: int, stop: int, rule: str) -> bool:
    """True when ``[start, stop)`` falls completely within a single server-time weekend (Sat 00:00..Sun 24:00)."""
    if stop <= start or (stop - start) > 2 * DAY_NS:
        return False
    srv_start = utc_to_server_sec(max(start, 0) // NS, rule)
    srv_end = utc_to_server_sec(max(stop - 1, 0) // NS, rule)
    dt_s = _EPOCH_UTC + timedelta(seconds=srv_start)
    dt_e = _EPOCH_UTC + timedelta(seconds=srv_end)
    if dt_s.weekday() < 5 or dt_e.weekday() < 5:
        return False
    rem_weekend = (7 - dt_s.weekday()) * 86400 - (dt_s.hour * 3600 + dt_s.minute * 60 + dt_s.second)
    return (srv_end - srv_start) < rem_weekend


def _translate_worker_message(message: str | None) -> str:
    if not message or message == "mt5_not_running":
        return t("MetaTrader 5 isn't running. Open it in Sources to load broker symbols.")
    if message == "mt5_not_found":
        return t("MetaTrader 5 installation was not found")
    if message == "mt5_not_logged_in":
        return t("MetaTrader 5 is not logged in to a trading account")
    if message.startswith("mt5_initialize_failed:"):
        detail = message.split(":", 1)[1].strip()
        return t("Could not connect to MetaTrader 5 ({detail})", detail=detail)
    return message


def _off_error(message: str | None = None) -> MarketError:
    raw_code = message if message in ("mt5_not_running", "mt5_not_found") else None
    return MarketError(
        "local_program_off",
        _translate_worker_message(message),
        source_id="mt5",
        details={
            "reason": "local_program_off",
            "program": "MetaTrader 5",
            **({"rawCode": raw_code} if raw_code else {}),
        },
        remedy={"label": t("Start MT5"), "action": "market.launch_source", "input": {"source": "mt5"}},
    )


def _disconnected_error() -> MarketError:
    return MarketError(
        "source_unavailable",
        t("MetaTrader 5 lost connection to the broker server"),
        source_id="mt5",
        details={"reason": "broker_disconnected"},
    )
