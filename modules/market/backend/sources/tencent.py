"""Tencent Finance snapshots (CN / HK / US) and A-share intraday trades (``tencent``).

Verified field units (against same-day Sina close samples):
- Volume (field 6):
  * CN Shanghai/Shenzhen Mainboard (``sh60*``, ``sz00*``), ChiNext (``sz30*``), BSE (``bj92*``),
    CN funds (``sh5*``, ``sz1*``), SSE indices (``sh000*``), and BSE indices (``bj899*``) are reported
    in **hands (lots of 100 shares)** -> ``× 100``.
  * CN convertible bonds (``sh110*``, ``sh111*``, ``sh113*``, ``sh118*``, ``sz123*``, ``sz127*``, ``sz128*``)
    are reported in **10-bond hands** -> ``× 10``.
  * CN STAR Market (``sh688*``, ``sh689*``), SZSE indices (``sz399*``), HK (``hk*``), and US (``us*``)
    are reported directly in **shares** -> ``× 1``.
- Turnover:
  * CN: 3rd slash-separated item of field 35 (``price/vol/turnover``), exact in CNY yuan
    (field 37 is in 10,000-CNY units).
  * HK / US: field 37, exact in HKD / USD.
- Stale deprecated BSE codes (``43*`` / ``83*`` / ``87*`` migrated to ``920*``) still return
  frozen quotes from their last trading day without HTTP error and are explicitly dropped.
"""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
from talyx_sdk.i18n import t

from .. import bars, calendars
from ..common import DAY_NS, NS, MarketError, iso_of_ns, now_ns
from .base import History, Source, Target, coverage, empty_history, row

QUOTES_URL = "https://qt.gtimg.cn/q="
MINUTES_URL = "https://ifzq.gtimg.cn/appstock/app/kline/mkline"
TICKS_URL = "https://stock.gtimg.cn/data/index.php"
MINUTE_URL = "https://web.ifzq.gtimg.cn/appstock/app/minute/query"
MAX_BATCH = 800

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_NY = ZoneInfo("America/New_York")
_LINE_RE = re.compile(r'v_([A-Za-z0-9_.]+)="([^"]*)"')
_OLD_BSE_RE = re.compile(r"^(?:bj)?(?:43|83|87)\d{4}(?:\.BJ)?$", re.IGNORECASE)
_HK_INDEX_MAP = {
    "^HSI": "hkHSI",
    "HSI": "hkHSI",
    "^HSTECH": "hkHSTECH",
    "HSTECH": "hkHSTECH",
    "^HSCE": "hkHSCEI",
    "HSCEI": "hkHSCEI",
}
_US_INDEX_MAP = {
    "^GSPC": "us.INX",
    "^IXIC": "us.IXIC",
    "^DJI": "us.DJI",
    "^NDX": "us.NDX",
    "^RUT": "us.RUT",
}


def is_deprecated_bse_code(code: str) -> bool:
    """True for legacy BSE codes (43xxxx / 83xxxx / 87xxxx) that return dead frozen Tencent quotes."""
    return bool(_OLD_BSE_RE.fullmatch(code.strip()))


def tencent_symbol(record: dict) -> str:
    """Convert a Market instrument record (CN, HK, US) to its Tencent query code."""
    market = record["venueId"]
    code = record["symbol"].strip().upper()
    if market == "CN":
        number, _, ex = code.partition(".")
        if ex == "SH":
            return f"sh{number}"
        if ex == "SZ":
            return f"sz{number}"
        if ex == "BJ":
            return f"bj{number}"
        raise MarketError("unsupported", t("Unsupported CN code {code}", code=code), source_id="tencent")
    if market == "HK":
        if code in _HK_INDEX_MAP:
            return _HK_INDEX_MAP[code]
        if code.startswith("^"):
            raise MarketError("unsupported", t("Unsupported HK index {code}", code=code), source_id="tencent")
        number = code.split(".", 1)[0].zfill(5)
        return f"hk{number}"
    if market == "US":
        if code in _US_INDEX_MAP:
            return _US_INDEX_MAP[code]
        if code.startswith("^"):
            raise MarketError("unsupported", t("Unsupported US index {code}", code=code), source_id="tencent")
        return f"us{code.replace('.', '_')}"
    raise MarketError("unsupported", t("Tencent does not cover market {market}", market=market), source_id="tencent")


_CN_BOND_PREFIXES = ("sh110", "sh111", "sh113", "sh118", "sz123", "sz127", "sz128")


def _volume_multiplier(tcode: str) -> float:
    """Volume unit multiplier to convert Tencent raw volume into shares/bonds.

    - ``hk*``, ``us*``, STAR equities (``sh688*``, ``sh689*``), SZSE indices (``sz399*``) -> ``1.0``
    - CN convertible bonds (``sh110/111/113/118*``, ``sz123/127/128*``) -> ``10.0`` (10 bonds/hand)
    - Other CN stocks/funds & SSE/BSE indices (``sh000*``, ``bj899*``) -> ``100.0`` (100 shares/hand)
    """
    low = tcode.lower()
    if low.startswith(("hk", "us", "sh688", "sh689", "sz399")):
        return 1.0
    if low.startswith(_CN_BOND_PREFIXES):
        return 10.0
    if low.startswith(("sh", "sz", "bj")):
        return 100.0
    return 1.0


def _parse_timestamp(raw: str, tcode: str) -> int | None:
    text = raw.strip()
    if not text:
        return None
    low = tcode.lower()
    try:
        if low.startswith(("sh", "sz", "bj")):
            # Format: YYYYMMDDHHMMSS in Asia/Shanghai
            if len(text) == 14 and text.isdigit():
                dt = datetime.strptime(text, "%Y%m%d%H%M%S").replace(tzinfo=_SHANGHAI)
                return int(dt.astimezone(UTC).timestamp()) * NS
        elif low.startswith("hk"):
            # Format: YYYY/MM/DD HH:MM:SS in Asia/Hong_Kong (same UTC+8 as Shanghai)
            dt = datetime.strptime(text, "%Y/%m/%d %H:%M:%S").replace(tzinfo=_SHANGHAI)
            return int(dt.astimezone(UTC).timestamp()) * NS
        elif low.startswith("us"):
            # Format: YYYY-MM-DD HH:MM:SS in America/New_York
            dt = datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=_NY)
            return int(dt.astimezone(UTC).timestamp()) * NS
    except ValueError:
        return None
    return None


def _float_or_none(val: str) -> float | None:
    text = val.strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _dec_str(val: float | None) -> str | None:
    if val is None or not np.isfinite(val):
        return None
    return np.format_float_positional(val, trim="-")


def parse_tencent_quotes(text: str) -> dict[str, dict[str, Any]]:
    """Parse Tencent ``qt.gtimg.cn`` response text into normalized quote dicts keyed by Tencent code.

    Drops deprecated BSE ``43/83/87`` dead quotes and empty/unparseable lines.
    """
    out: dict[str, dict[str, Any]] = {}
    for match in _LINE_RE.finditer(text):
        tcode = match.group(1)
        payload = match.group(2)
        if not payload or is_deprecated_bse_code(tcode):
            continue
        fields = payload.split("~")
        if len(fields) < 38:
            continue
        price = _float_or_none(fields[3])
        prev_close = _float_or_none(fields[4])
        open_p = _float_or_none(fields[5])
        raw_vol = _float_or_none(fields[6])
        if price is None or price <= 0:
            continue
        # Volume in shares/bonds (STAR, SZSE indices, HK, US ×1; CN convertible bonds ×10; other CN ×100).
        volume_shares = None if raw_vol is None else raw_vol * _volume_multiplier(tcode)
        # Turnover: CN uses 3rd slash-separated item of field 35 (exact CNY); HK/US use field 37.
        turnover: float | None = None
        if tcode.lower().startswith(("sh", "sz", "bj")):
            parts35 = fields[35].split("/")
            if len(parts35) >= 3:
                turnover = _float_or_none(parts35[2])
        else:
            turnover = _float_or_none(fields[37])
        bid = _float_or_none(fields[9])
        ask = _float_or_none(fields[19])
        if bid is not None and bid <= 0:
            bid = None
        if ask is not None and ask <= 0:
            ask = None
        high = _float_or_none(fields[33])
        low = _float_or_none(fields[34])
        change = _float_or_none(fields[31])
        change_pct = _float_or_none(fields[32])
        as_of_ns = _parse_timestamp(fields[30], tcode)
        as_of = str(as_of_ns) if as_of_ns is not None else str(now_ns())
        out[tcode] = {
            "tcode": tcode,
            "name": fields[1],
            "code": fields[2],
            "price": price,
            "prevClose": prev_close,
            "limitUp": _float_or_none(fields[47]) if len(fields) > 47 and tcode.startswith(("sh", "sz", "bj")) else None,
            "open": open_p,
            "high": high,
            "low": low,
            "bid": bid,
            "ask": ask,
            "volume": volume_shares,
            "turnover": turnover,
            "change": change,
            "changePct": change_pct,
            "asOfNs": as_of_ns,
            "quote": {
                "price": _dec_str(price),
                "last": _dec_str(price),
                "bid": _dec_str(bid),
                "ask": _dec_str(ask),
                "mark": None,
                "index": None,
                "change": _dec_str(change),
                "changePercent": _dec_str(change_pct),
                "changeBasis": "previous_session_close",
                "asOf": as_of,
                "fieldAsOf": {"price": as_of, **({"bid": as_of} if bid is not None else {}),
                              **({"ask": as_of} if ask is not None else {})},
                "delayed": False,
            },
        }
    return out


def parse_tencent_ticks(text: str, tcode: str, trading_day: date | None = None) -> list[dict[str, Any]]:
    """Parse Tencent intraday tick detail response (``v_detail_data_sz000001=[0,"idx/HH:MM:SS/price/chg/vol/amt/B|..."]``)."""
    match = re.search(r'"([^"]+)"', text)
    if not match:
        return []
    day = trading_day or datetime.now(_SHANGHAI).date()
    mult = _volume_multiplier(tcode)
    out: list[dict[str, Any]] = []
    for entry in match.group(1).split("|"):
        parts = entry.split("/")
        if len(parts) < 7:
            continue
        seq, hms, price_s, _chg, vol_s, amt_s, flag = parts[:7]
        try:
            hh, mm, ss = (int(x) for x in hms.split(":"))
            dt = datetime(day.year, day.month, day.day, hh, mm, ss, tzinfo=_SHANGHAI)
            ts_ns = int(dt.astimezone(UTC).timestamp()) * NS
            price = float(price_s)
            size = float(vol_s) * mult
            amount = float(amt_s)
        except (ValueError, TypeError):
            continue
        side = "buy" if flag == "B" else "sell" if flag == "S" else None
        out.append({
            "id": seq,
            "time": ts_ns,
            "price": price,
            "size": size,
            "amount": amount,
            "side": side,
        })
    return out


def _minute_rows(tcode: str, rows: list, midnight: int, as_of: int) -> bars.Columns:
    """Tencent labels each minute by its end. Match the exchange grid, including the lunch break."""
    opens, closes = calendars.bar_grid("XSHG", "1m", midnight, midnight + DAY_NS)
    day = datetime.fromtimestamp(midnight / NS, _SHANGHAI).strftime("%Y%m%d")
    positions = {int((end - midnight) // (60 * NS)): i for i, end in enumerate(closes)}
    values = {}
    for candle in rows:
        stamp = candle[0]
        if len(stamp) != 12 or not stamp.startswith(day):
            continue
        pos = positions.get(int(stamp[8:10]) * 60 + int(stamp[10:]))
        if pos is None or opens[pos] > as_of:
            continue
        opening, close, high, low, volume = map(float, candle[1:6])
        values[pos] = (opening, high, low, close, volume * _volume_multiplier(tcode))
    if not values:
        return bars.empty()
    keys = sorted(values)
    data = np.asarray([values[key] for key in keys], dtype=np.float64)
    return {"time": opens[keys], "close_time": closes[keys],
            **dict(zip(bars.BAR_COLUMNS[2:], data.T, strict=True))}


def parse_tencent_minute(payload: Any, tcode: str) -> dict[str, Any] | None:
    """Parse Tencent ``minute/query`` JSON into single-day intraday points for CN and HK.

    Rules enforced:
    - CN (``sh*``, ``sz*``, ``bj*``) and HK (``hk*``) only; US and deprecated BSE codes return ``None``.
    - CN after-hours pricing rows strictly after ``15:00`` (e.g. ``15:01``–``15:30``) are discarded.
    - HK closing auction rows ``16:00``–``16:08`` are folded into the final regular bar.
    - Cumulative volume and turnover are first-differenced (negative anomalies clamped to ``0``),
      converting volume strictly with ``_volume_multiplier(tcode)``.
    - Never persisted to ``Market.store`` (no real minute OHLC).
    """
    low = (tcode or "").strip().lower()
    if not low or is_deprecated_bse_code(low):
        return None
    is_cn = low.startswith(("sh", "sz", "bj"))
    is_hk = low.startswith("hk")
    if not (is_cn or is_hk):
        return None
    if not isinstance(payload, dict):
        return None
    data_root = payload.get("data")
    if not isinstance(data_root, dict):
        return None
    node = data_root.get(tcode) or data_root.get(low)
    if not isinstance(node, dict):
        return None
    inner = node.get("data")
    if not isinstance(inner, dict):
        return None
    raw_rows = inner.get("data")
    if not isinstance(raw_rows, list) or not raw_rows:
        return None

    date_raw = str(inner.get("date") or inner.get("day") or "").strip().replace("-", "")
    if len(date_raw) == 8 and date_raw.isdigit():
        try:
            day = date(int(date_raw[:4]), int(date_raw[4:6]), int(date_raw[6:8]))
        except ValueError:
            day = datetime.now(_SHANGHAI).date()
    else:
        day = datetime.now(_SHANGHAI).date()

    qt_node = node.get("qt")
    qt_arr = (qt_node.get(tcode) or qt_node.get(low)) if isinstance(qt_node, dict) else None
    if not isinstance(qt_arr, list):
        qt_arr = []

    def _qt_float(idx: int) -> float | None:
        if idx < len(qt_arr):
            return _float_or_none(str(qt_arr[idx]))
        return None

    prev_close = _qt_float(4)
    qt_last = _qt_float(3)
    qt_open = _qt_float(5)
    qt_raw_vol = _qt_float(6)
    qt_change = _qt_float(31)
    qt_pct = _qt_float(32)
    qt_high = _qt_float(33)
    qt_low = _qt_float(34)
    qt_turnover: float | None = None
    if is_cn and len(qt_arr) > 35:
        parts35 = str(qt_arr[35]).split("/")
        if len(parts35) >= 3:
            qt_turnover = _float_or_none(parts35[2])
    elif not is_cn and len(qt_arr) > 37:
        qt_turnover = _float_or_none(str(qt_arr[37]))

    mult = _volume_multiplier(tcode)
    points: list[dict[str, Any]] = []
    prev_cum_vol: float | None = None
    prev_cum_amt: float | None = None

    for raw in raw_rows:
        if not isinstance(raw, str):
            continue
        parts = raw.split()
        if len(parts) < 2:
            continue
        hhmm = parts[0].strip()
        if len(hhmm) != 4 or not hhmm.isdigit():
            continue
        hh, mm = int(hhmm[:2]), int(hhmm[2:4])
        if hh > 23 or mm > 59:
            continue
        price = _float_or_none(parts[1])
        if price is None or not np.isfinite(price) or price <= 0:
            continue

        cum_vol = _float_or_none(parts[2]) if len(parts) >= 3 else None
        cum_amt = _float_or_none(parts[3]) if len(parts) >= 4 else None

        if is_cn:
            if (hh, mm) > (15, 0):
                # Discard CN after-hours fixed-price rows (15:01–15:30); do not fold into 15:00.
                continue
        else:
            if (hh, mm) > (16, 8) or (hh, mm) < (9, 30):
                continue

        if cum_vol is not None and np.isfinite(cum_vol):
            delta_vol_raw = max(0.0, cum_vol) if prev_cum_vol is None else max(0.0, cum_vol - prev_cum_vol)
            prev_cum_vol = cum_vol
        else:
            delta_vol_raw = 0.0
        if cum_amt is not None and np.isfinite(cum_amt):
            delta_amt = max(0.0, cum_amt) if prev_cum_amt is None else max(0.0, cum_amt - prev_cum_amt)
            prev_cum_amt = cum_amt
        else:
            delta_amt = 0.0
        bar_vol = delta_vol_raw * mult

        if is_hk and (hh, mm) > (16, 0):
            # Fold HK 16:01–16:08 closing auction rows into the regular session's last bar (e.g. 16:00).
            if points:
                points[-1]["c"] = price
                points[-1]["v"] = points[-1]["v"] + bar_vol
                points[-1]["turnover"] = points[-1].get("turnover", 0.0) + delta_amt
            else:
                dt = datetime(day.year, day.month, day.day, 16, 0, 0, tzinfo=_SHANGHAI)
                ts_ns = int(dt.astimezone(UTC).timestamp()) * NS
                points.append({"t": iso_of_ns(ts_ns), "c": price, "v": bar_vol, "turnover": delta_amt})
            continue

        dt = datetime(day.year, day.month, day.day, hh, mm, 0, tzinfo=_SHANGHAI)
        ts_ns = int(dt.astimezone(UTC).timestamp()) * NS
        points.append({"t": iso_of_ns(ts_ns), "c": price, "v": bar_vol, "turnover": delta_amt})

    if not points:
        return None

    closes = [p["c"] for p in points]
    if len(closes) > 80:
        step = max(1, len(closes) // 64)
        spark = [closes[i] for i in range(0, len(closes), step)]
        if spark[-1] != closes[-1]:
            spark.append(closes[-1])
    else:
        spark = list(closes)

    last_px = qt_last if (qt_last is not None and qt_last > 0) else closes[-1]
    eff_prev = prev_close if (prev_close is not None and prev_close > 0) else None
    chg_v = qt_change
    if chg_v is None and eff_prev is not None:
        chg_v = round(last_px - eff_prev, 6)
    pct_v = qt_pct
    if pct_v is None and eff_prev is not None:
        pct_v = round((last_px / eff_prev - 1.0) * 100.0, 2)
    qt_volume = (qt_raw_vol * mult) if (qt_raw_vol is not None and np.isfinite(qt_raw_vol) and qt_raw_vol >= 0) else None
    if qt_turnover is not None and (not np.isfinite(qt_turnover) or qt_turnover < 0):
        qt_turnover = None

    return {
        "tcode": tcode,
        "date": day.isoformat(),
        "prev": eff_prev,
        "last": last_px,
        "open": qt_open if (qt_open is not None and qt_open > 0) else closes[0],
        "high": qt_high if (qt_high is not None and qt_high > 0) else max(closes),
        "low": qt_low if (qt_low is not None and qt_low > 0) else min(closes),
        "change": chg_v,
        "pct": pct_v,
        "volume": qt_volume,
        "turnover": qt_turnover,
        "points": points,
        "spark": spark,
    }


class TencentSource(Source):
    """Real-time snapshots for CN/HK/US (up to 800 symbols/request) + CN live trades."""

    id = "tencent"
    descriptor = {
        "name": "Tencent Finance",
        "sourceIds": ["tencent"],
        "kinds": ["quotes", "trades"],
        "assetClasses": ["equity", "fund", "index"],
        "credentials": "none",
        "paid": False,
        "supports": ["history", "live"],
    }

    quotes_url = QUOTES_URL
    minutes_url = MINUTES_URL
    ticks_url = TICKS_URL
    poll_seconds = 3.0
    max_tick_pages = 250

    def supports_historical_download(self, source_id: str, instrument: dict[str, Any], kind: str) -> bool:
        return kind != "trades"

    async def describe(self, source_id: str) -> dict:
        return coverage([
            row({"markets": ["CN"], "assetClasses": ["equity", "fund", "index"]}, "quotes", live="realtime"),
            row({"markets": ["HK", "US"], "assetClasses": ["equity", "fund", "index"]}, "quotes", live="delayed"),
            row({"markets": ["CN"], "assetClasses": ["equity", "fund"]}, "trades", [("1m", "P1D", 10000)],
                live="realtime"),
        ], concurrency=4, rpm=None)

    async def probe(self, source_id: str) -> dict:
        # The latest snapshot is also available when the exchange is closed.
        text = await self._fetch_text(f"{self.quotes_url}sh600519")
        item = parse_tencent_quotes(text).get("sh600519")
        if not item or item["asOfNs"] is None or not np.isfinite(item["price"]):
            raise MarketError("no_data", t("No quote returned for {symbol}", symbol="600519.SH"), source_id=source_id)
        return item["quote"]

    async def chart_snapshot(self, source_id: str, instrument: dict, base: str) -> tuple[int, bars.Columns]:
        """Current A-share session only. Never advertise these snapshots as archival history."""
        code = tencent_symbol(instrument)
        if base == "1m":
            payload = await self.egress.json(source_id, self.minutes_url, params={"param": f"{code},m1,,240"}, timeout=10)
            data = payload["data"][code]
            fields = data["qt"][code]
            text = f'v_{code}="{"~".join(fields)}"'
        else:
            text = await self._fetch_text(f"{self.quotes_url}{code}")
        item = parse_tencent_quotes(text).get(code)
        missing = MarketError("no_data", t("No quote returned for {symbol}", symbol=instrument["symbol"]),
                              source_id=source_id)
        if not item or not item["asOfNs"]:
            raise missing
        as_of = item["asOfNs"]
        midnight = (as_of + 8 * 3600 * NS) // DAY_NS * DAY_NS - 8 * 3600 * NS
        if base == "1m":
            rows = _minute_rows(code, data["m1"], midnight, as_of)
            # The snapshot can move before Tencent refreshes the forming minute's OHLC.
            if bars.length(rows) and rows["time"][-1] <= as_of < rows["close_time"][-1]:
                rows["close"][-1] = item["price"]
                rows["high"][-1] = max(rows["high"][-1], item["price"])
                rows["low"][-1] = min(rows["low"][-1], item["price"])
        else:
            opens, closes = calendars.bar_grid("XSHG", "1d", midnight, midnight + DAY_NS)
            if not len(opens):
                raise missing
            rows = {"time": opens, "close_time": closes,
                    **{key: np.asarray([item[key]], dtype=np.float64) for key in ("open", "high", "low", "volume")},
                    "close": np.asarray([item["price"]], dtype=np.float64)}
        if (not bars.length(rows) or not all(np.isfinite(rows[key]).all() for key in bars.BAR_COLUMNS[2:])
                or np.any(rows["low"] <= 0) or np.any(rows["volume"] < 0) or bars.inconsistent(rows).any()):
            raise missing
        return as_of, rows

    async def _latest_trading_day(self, tcode: str) -> date | None:
        """Query the lightweight Tencent quote snapshot to determine the actual trading date of the tick feed."""
        text = await self._fetch_text(f"{self.quotes_url}{tcode}")
        parsed = parse_tencent_quotes(text)
        item = parsed.get(tcode)
        as_of_ns = item.get("asOfNs") if item else None
        if as_of_ns is None:
            return None
        return datetime.fromtimestamp(as_of_ns / NS, tz=UTC).astimezone(_SHANGHAI).date()

    async def history(self, source_id: str, target: Target, kind: str, timeframe: str | None, price_basis: str,
                      start: int, end: int, archive: tuple[str, int] | None = None) -> History:
        """Paginated intraday A-share trades for the snapshot-confirmed latest Shanghai trading day."""
        if kind != "trades" or target.instrument["venueId"] != "CN":
            raise MarketError("unsupported", t("Tencent history only provides A-share intraday trades"),
                              source_id=self.id)
        tcode = tencent_symbol(target.instrument)
        actual_day = await self._latest_trading_day(tcode)
        if actual_day is None:
            return empty_history("source_has_none")
        day_start_ns = int(datetime(actual_day.year, actual_day.month, actual_day.day, tzinfo=_SHANGHAI).astimezone(UTC).timestamp()) * NS
        day_end_ns = day_start_ns + 86400 * NS
        if end <= day_start_ns or start >= day_end_ns:
            return empty_history("source_has_none")

        seen_ids: set[str] = set()
        times: list[int] = []
        prices: list[float] = []
        sizes: list[float] = []
        sides: list[int] = []
        for page in range(self.max_tick_pages):
            text = await self._fetch_text(
                self.ticks_url,
                params={"appn": "detail", "action": "data", "c": tcode, "p": str(page)},
            )
            ticks = parse_tencent_ticks(text, tcode, trading_day=actual_day)
            if not ticks:
                break
            added_in_page = 0
            for item in ticks:
                tid = item["id"]
                if tid in seen_ids:
                    continue
                seen_ids.add(tid)
                added_in_page += 1
                ts_ns = int(item["time"])
                if start <= ts_ns < end:
                    times.append(ts_ns)
                    prices.append(float(item["price"]))
                    sizes.append(float(item["size"]))
                    side = item["side"]
                    sides.append(1 if side == "buy" else -1 if side == "sell" else 0)
            if added_in_page == 0 or len(ticks) < 60:
                break
        if not times:
            return empty_history("source_has_none")
        t_arr = np.asarray(times, dtype=np.int64)
        order = np.argsort(t_arr, kind="mergesort")
        cols = {
            "time": t_arr[order],
            "price": np.asarray(prices, dtype=np.float64)[order],
            "size": np.asarray(sizes, dtype=np.float64)[order],
            "side": np.asarray(sides, dtype=np.int8)[order],
        }
        return History(cols)

    async def _fetch_text(self, url: str, params: dict[str, Any] | None = None) -> str:
        body = await self.egress.bytes(self.id, url, params=params, timeout=15)
        try:
            return body.decode("gb18030")
        except UnicodeDecodeError:
            return body.decode("utf-8", errors="replace")

    async def quotes(self, source_id: str, targets: list[Target], basis: str) -> dict[str, dict]:
        out: dict[str, dict] = {}
        mapping: list[tuple[Target, str]] = []
        for target in targets:
            inst_id = target.instrument["instrumentId"]
            if target.instrument["venueId"] == "CN" and is_deprecated_bse_code(target.instrument["symbol"]):
                out[inst_id] = {"problem": MarketError("no_data", t("Deprecated BSE code {code}", code=target.instrument["symbol"]),
                                                       source_id=self.id).problem()}
                continue
            try:
                tcode = tencent_symbol(target.instrument)
            except MarketError as exc:
                out[inst_id] = {"problem": exc.problem()}
                continue
            mapping.append((target, tcode))

        for i in range(0, len(mapping), MAX_BATCH):
            batch = mapping[i:i + MAX_BATCH]
            query = ",".join(tcode for _, tcode in batch)
            text = await self._fetch_text(f"{self.quotes_url}{query}")
            parsed = parse_tencent_quotes(text)
            for target, tcode in batch:
                inst_id = target.instrument["instrumentId"]
                item = parsed.get(tcode)
                if item is None:
                    out[inst_id] = {"problem": MarketError("no_data", t("No quote returned for {symbol}", symbol=target.instrument["symbol"]),
                                                           source_id=self.id).problem()}
                else:
                    out[inst_id] = {"quote": item["quote"]}
        return out

    async def live(self, source_id: str, target: Target, kind: str, timeframe: str | None,
                   price_basis: str = "last", depth: int | None = None):
        tcode = tencent_symbol(target.instrument)
        mode = "live" if target.instrument["venueId"] == "CN" else "delayed"
        yield {"type": "subscribed", "mode": mode}
        degraded = False
        if kind == "quotes":
            while True:
                try:
                    text = await self._fetch_text(f"{self.quotes_url}{tcode}")
                    parsed = parse_tencent_quotes(text)
                    if tcode in parsed:
                        if degraded:
                            degraded = False
                            yield {"type": "subscribed", "mode": mode}
                        yield {"type": "ticker", "quote": parsed[tcode]["quote"]}
                except MarketError as exc:
                    degraded = True
                    yield {"type": "gap", "problem": exc.problem()}
                await asyncio.sleep(self.poll_seconds)
        elif kind == "trades":
            if target.instrument["venueId"] != "CN":
                raise MarketError("unsupported", t("Tencent live trades apply only to A-shares"), source_id=self.id)
            seen_ids: set[str] = set()
            page = 0
            actual_day: date | None = None
            last_day_check = 0.0
            while True:
                try:
                    now_m = asyncio.get_running_loop().time()
                    if actual_day is None or now_m - last_day_check >= 60.0:
                        checked_day = await self._latest_trading_day(tcode)
                        last_day_check = now_m
                        if checked_day is not None and checked_day != actual_day:
                            actual_day = checked_day
                            page = 0
                            seen_ids.clear()
                    if actual_day is None:
                        await asyncio.sleep(self.poll_seconds)
                        continue
                    text = await self._fetch_text(
                        self.ticks_url,
                        params={"appn": "detail", "action": "data", "c": tcode, "p": str(page)},
                    )
                    if degraded:
                        degraded = False
                        yield {"type": "subscribed", "mode": "live"}
                    ticks = parse_tencent_ticks(text, tcode, actual_day)
                    if not ticks and page > 0:
                        page -= 1
                    else:
                        batch_rows: list[dict[str, Any]] = []
                        for item in ticks:
                            if item["id"] in seen_ids:
                                continue
                            seen_ids.add(item["id"])
                            batch_rows.append({
                                "id": str(item["id"]),
                                "time": str(item["time"]),
                                "price": _dec_str(item["price"]) or "0",
                                "amount": _dec_str(item["size"]) or "0",
                                "side": item["side"],
                            })
                        if batch_rows:
                            yield {"type": "trades", "rows": batch_rows}
                        # Probe page + 1 only when the current page is full, advancing only if rows exist.
                        while len(ticks) >= 70:
                            next_text = await self._fetch_text(
                                self.ticks_url,
                                params={"appn": "detail", "action": "data", "c": tcode, "p": str(page + 1)},
                            )
                            next_ticks = parse_tencent_ticks(next_text, tcode, actual_day)
                            if not next_ticks:
                                break
                            page += 1
                            ticks = next_ticks
                            next_rows: list[dict[str, Any]] = []
                            for item in ticks:
                                if item["id"] in seen_ids:
                                    continue
                                seen_ids.add(item["id"])
                                next_rows.append({
                                    "id": str(item["id"]),
                                    "time": str(item["time"]),
                                    "price": _dec_str(item["price"]) or "0",
                                    "amount": _dec_str(item["size"]) or "0",
                                    "side": item["side"],
                                })
                            if next_rows:
                                yield {"type": "trades", "rows": next_rows}
                except MarketError as exc:
                    degraded = True
                    yield {"type": "gap", "problem": exc.problem()}
                await asyncio.sleep(self.poll_seconds)
        else:
            raise MarketError("unsupported", t("Tencent does not stream {kind}", kind=kind), source_id=self.id)
