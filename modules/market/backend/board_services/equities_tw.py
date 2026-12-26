"""Taiwan equities board service (TWSE + TPEx): 3-state coherent date model, core 120 MIS live polling,
official valuation/market cap, Three Major Institutional Investors merge, and ``^TPEX`` intraday sampler.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from talyx_sdk.i18n import mark, t

from .. import calendars
from ..common import NS, MarketError, iso_of_ns, now_ns
from ..routing import in_worker
from ..sources.tw_industries import classify_tw_security, is_tw_warrant
from ..sources.twse import CALENDAR as TW_CALENDAR
from .common import _build_map_groups, _opt_float, filter_liquid_tw_movers

logger = logging.getLogger(__name__)

_TAIPEI = ZoneInfo("Asia/Taipei")
_TW_ETF_GROUP = mark("ETFs")

# Cold-start liquid core 120 fallback (90 TWSE + 30 TPEx) used only before full EOD cache is populated.
_TWSE_CORE_FALLBACK: tuple[str, ...] = (
    "2330.TW", "2317.TW", "2454.TW", "2308.TW", "2382.TW", "2881.TW", "2882.TW", "2891.TW", "2412.TW", "3711.TW",
    "2303.TW", "2886.TW", "2884.TW", "2885.TW", "1216.TW", "2002.TW", "2357.TW", "2345.TW", "3008.TW", "3034.TW",
    "3231.TW", "2379.TW", "2301.TW", "2327.TW", "2395.TW", "2603.TW", "2609.TW", "2615.TW", "2880.TW", "2883.TW",
    "2887.TW", "2890.TW", "2892.TW", "5880.TW", "5871.TW", "5876.TW", "1301.TW", "1303.TW", "1326.TW", "6505.TW",
    "1101.TW", "1102.TW", "1402.TW", "2207.TW", "2912.TW", "3045.TW", "4904.TW", "4938.TW", "6669.TW", "3017.TW",
    "3037.TW", "2376.TW", "2377.TW", "2324.TW", "2353.TW", "2356.TW", "2383.TW", "2408.TW", "2409.TW", "3481.TW",
    "2344.TW", "2337.TW", "2360.TW", "2368.TW", "2313.TW", "2347.TW", "2354.TW", "2371.TW", "2385.TW", "2449.TW",
    "2474.TW", "2492.TW", "2498.TW", "3044.TW", "3443.TW", "3661.TW", "3653.TW", "6415.TW", "6770.TW", "1504.TW",
    "1513.TW", "1519.TW", "1605.TW", "2105.TW", "2618.TW", "2610.TW", "0050.TW", "0056.TW", "00878.TW", "00919.TW",
)

_TPEX_CORE_FALLBACK: tuple[str, ...] = (
    "6488.TWO", "8069.TWO", "3529.TWO", "5347.TWO", "5274.TWO", "3293.TWO", "8299.TWO", "3105.TWO", "6147.TWO", "6182.TWO",
    "5483.TWO", "3324.TWO", "3374.TWO", "3260.TWO", "4966.TWO", "6223.TWO", "6274.TWO", "6510.TWO", "6547.TWO", "4128.TWO",
    "4743.TWO", "6472.TWO", "5371.TWO", "5425.TWO", "6121.TWO", "6188.TWO", "8086.TWO", "3081.TWO", "00679B.TWO", "00687B.TWO",
)


def tw_expected_trade_day(now_epoch_ns: int | None = None) -> str:
    """Return expected latest Taiwan trading date (``YYYY-MM-DD``) in ``Asia/Taipei``.

    Before 09:00 TST on a trading day returns previous trading day ``T-1``; from 09:00 TST onward returns ``T``.
    On weekends and holidays returns the most recent completed trading day.
    """
    ns = now_ns() if now_epoch_ns is None else now_epoch_ns
    tp_now = datetime.fromtimestamp(ns / NS, tz=UTC).astimezone(_TAIPEI)
    tp_today = tp_now.date()
    try:
        sess = calendars.sessions(TW_CALENDAR, tp_today - timedelta(days=20), tp_today)
        days: list[date] = []
        for s in sess.get("sessions") or []:
            d = datetime.fromtimestamp(int(s["open"]) / NS, tz=UTC).astimezone(_TAIPEI).date()
            if d <= tp_today and (not days or days[-1] != d):
                days.append(d)
        if days:
            if days[-1] == tp_today and (tp_now.hour, tp_now.minute) < (9, 0) and len(days) >= 2:
                return days[-2].isoformat()
            return days[-1].isoformat()
    except (ValueError, KeyError, RuntimeError):
        pass
    cur = tp_today
    if (tp_now.hour, tp_now.minute) < (9, 0):
        cur -= timedelta(days=1)
    while cur.weekday() >= 5:
        cur -= timedelta(days=1)
    return cur.isoformat()


def merge_institutional_flow(
    twse_flow: dict[str, Any] | None,
    tpex_flow: dict[str, Any] | None,
    prev_cached: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Deterministic 3-step date-coherence merge for Three Major Institutional Investors (TWSE + TPEx).

    1. Same date on both exchanges -> sum & return ``scope="combined"``.
    2. Mismatched dates (or one missing) while a prior ``combined`` cache exists -> keep prior cache unchanged.
    3. Cold start without prior ``combined`` cache -> return newer available single exchange with explicit ``scope``.
    """
    twse_date = str(twse_flow.get("date") or "") if isinstance(twse_flow, dict) else ""
    tpex_date = str(tpex_flow.get("date") or "") if isinstance(tpex_flow, dict) else ""

    if twse_date and tpex_date and twse_date == tpex_date:
        foreign = float(twse_flow["foreign"]) + float(tpex_flow["foreign"])  # type: ignore[index]
        trust = float(twse_flow["trust"]) + float(tpex_flow["trust"])  # type: ignore[index]
        dealer = float(twse_flow["dealer"]) + float(tpex_flow["dealer"])  # type: ignore[index]
        return {
            "asOfDate": twse_date,
            "scope": "combined",
            "foreign": foreign,
            "trust": trust,
            "dealer": dealer,
            "total": foreign + trust + dealer,
        }

    if isinstance(prev_cached, dict) and prev_cached.get("scope") == "combined" and prev_cached.get("asOfDate"):
        return dict(prev_cached)

    candidates: list[tuple[str, str, dict[str, Any]]] = []
    if twse_date and isinstance(twse_flow, dict):
        candidates.append((twse_date, "twse_only", twse_flow))
    if tpex_date and isinstance(tpex_flow, dict):
        candidates.append((tpex_date, "tpex_only", tpex_flow))
    if not candidates:
        return dict(prev_cached) if isinstance(prev_cached, dict) else None
    candidates.sort(key=lambda x: x[0], reverse=True)
    as_of, scope, chosen = candidates[0]
    foreign = float(chosen["foreign"])
    trust = float(chosen["trust"])
    dealer = float(chosen["dealer"])
    return {
        "asOfDate": as_of,
        "scope": scope,
        "foreign": foreign,
        "trust": trust,
        "dealer": dealer,
        "total": foreign + trust + dealer,
    }


def select_core_120_symbols(
    eod_rows: list[dict[str, Any]] | None = None,
    *,
    twse_limit: int = 90,
    tpex_limit: int = 30,
) -> list[str]:
    """Select dynamic top-90 TWSE + top-30 TPEx liquid core symbols from cached EOD rows, padded by blue-chip fallback."""
    twse_ranked: list[str] = []
    tpex_ranked: list[str] = []
    if eod_rows:
        liquid_twse = [
            r for r in eod_rows
            if str(r.get("symbol") or "").upper().endswith(".TW")
            and r.get("assetClass") in ("equity", "fund", None)
            and not is_tw_warrant(str(r.get("symbol") or ""))
        ]
        liquid_tpex = [
            r for r in eod_rows
            if str(r.get("symbol") or "").upper().endswith(".TWO")
            and r.get("assetClass") in ("equity", "fund", None)
            and not is_tw_warrant(str(r.get("symbol") or ""))
        ]
        liquid_twse.sort(key=lambda r: (-(r.get("turnover") or 0.0), -(r.get("cap") or 0.0)))
        liquid_tpex.sort(key=lambda r: (-(r.get("turnover") or 0.0), -(r.get("cap") or 0.0)))
        for r in liquid_twse:
            sym = str(r.get("symbol") or "").upper()
            if sym and sym not in twse_ranked:
                twse_ranked.append(sym)
                if len(twse_ranked) >= twse_limit:
                    break
        for r in liquid_tpex:
            sym = str(r.get("symbol") or "").upper()
            if sym and sym not in tpex_ranked:
                tpex_ranked.append(sym)
                if len(tpex_ranked) >= tpex_limit:
                    break

    for sym in _TWSE_CORE_FALLBACK:
        if len(twse_ranked) >= twse_limit:
            break
        if sym not in twse_ranked:
            twse_ranked.append(sym)
    for sym in _TPEX_CORE_FALLBACK:
        if len(tpex_ranked) >= tpex_limit:
            break
        if sym not in tpex_ranked:
            tpex_ranked.append(sym)
    return [*twse_ranked[:twse_limit], *tpex_ranked[:tpex_limit]]


def resolve_eod_coherence(
    mi_index: dict[str, Any] | None,
    tpex_quotes: dict[str, Any] | None,
) -> dict[str, Any]:
    """Select strictly date-coherent EOD rows from TWSE ``MI_INDEX`` and TPEx ``tpex_mainboard_quotes``.

    Never mixes T-day rows from one exchange with T-1 rows from the other exchange.
    """
    twse_rows = list((mi_index or {}).get("rows") or [])
    tpex_rows = list((tpex_quotes or {}).get("rows") or [])
    twse_date = str((mi_index or {}).get("date") or "") if twse_rows else ""
    tpex_date = str((tpex_quotes or {}).get("date") or "") if tpex_rows else ""

    if twse_date and tpex_date and twse_date == tpex_date:
        twse_to = _opt_float((mi_index or {}).get("marketTurnover"))
        tpex_to = _opt_float((tpex_quotes or {}).get("marketTurnover"))
        total_to = (twse_to or 0.0) + (tpex_to or 0.0)
        return {
            "mode": "eod_full",
            "tradeDate": twse_date,
            "settledExchanges": ["TWSE", "TPEx"],
            "rows": [*twse_rows, *tpex_rows],
            "indices": dict((mi_index or {}).get("indices") or {}),
            "marketTurnover": total_to if total_to > 0 else None,
        }

    if twse_date and (not tpex_date or twse_date > tpex_date):
        return {
            "mode": "eod_partial",
            "tradeDate": twse_date,
            "settledExchanges": ["TWSE"],
            "rows": twse_rows,
            "indices": dict((mi_index or {}).get("indices") or {}),
            "marketTurnover": _opt_float((mi_index or {}).get("marketTurnover")),
        }

    if tpex_date:
        return {
            "mode": "eod_partial",
            "tradeDate": tpex_date,
            "settledExchanges": ["TPEx"],
            "rows": tpex_rows,
            "indices": {},
            "marketTurnover": _opt_float((tpex_quotes or {}).get("marketTurnover")),
        }

    return {
        "mode": None,
        "tradeDate": None,
        "settledExchanges": [],
        "rows": [],
        "indices": {},
        "marketTurnover": None,
    }


def parse_fugle_snapshot_rows(
    tse_rows: list[dict[str, Any]] | None,
    otc_rows: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    """Normalize paid Fugle ``/snapshot/quotes/{TSE,OTC}`` rows with strict single-date coherence.

    Fugle snapshot ``tradeVolume`` is in lots (1,000 shares) for equities and funds; ``complete`` is
    True only when BOTH TSE and OTC produced valid rows on the exact same trade date.
    """
    tse_list = [item for item in (tse_rows or ()) if isinstance(item, dict)]
    otc_list = [item for item in (otc_rows or ()) if isinstance(item, dict)]
    raw_combined: list[tuple[str, dict[str, Any]]] = [
        *[(".TW", item) for item in tse_list],
        *[(".TWO", item) for item in otc_list],
    ]
    if not raw_combined:
        return {"date": None, "rows": [], "marketTurnover": None, "complete": False}

    tse_dates = [str(item.get("date") or "")[:10] for item in tse_list if item.get("date")]
    otc_dates = [str(item.get("date") or "")[:10] for item in otc_list if item.get("date")]
    tse_date = max(tse_dates) if tse_dates else None
    otc_date = max(otc_dates) if otc_dates else None
    all_dates = [d for d in (tse_date, otc_date) if d]
    latest_date = max(all_dates) if all_dates else None

    rows: list[dict[str, Any]] = []
    total_to = 0.0
    has_tse = False
    has_otc = False
    for suffix, item in raw_combined:
        row_date = str(item.get("date") or "")[:10] if item.get("date") else None
        if latest_date and row_date and row_date != latest_date:
            continue
        bare = str(item.get("symbol") or "").strip().upper().split(".", 1)[0]
        name = str(item.get("name") or "").strip() or None
        classified = classify_tw_security(bare, name)
        if classified is None:
            continue
        asset_class, security_type, currency = classified
        last = _opt_float(item.get("lastPrice"))
        if last is None or last <= 0:
            last = _opt_float(item.get("closePrice"))
        if last is not None and last <= 0:
            last = None
        prev = _opt_float(item.get("previousClose"))
        chg = _opt_float(item.get("change"))
        pct = _opt_float(item.get("changePercent"))
        if prev is None and last is not None and chg is not None:
            prev = last - chg
        if pct is None and last is not None and prev is not None and prev > 0:
            pct = round((last / prev - 1.0) * 100.0, 2)
        vol_raw = _opt_float(item.get("tradeVolume"))
        if vol_raw is None:
            vol = None
        elif asset_class in ("equity", "fund"):
            vol = vol_raw * 1000.0
        else:
            vol = vol_raw
        to = _opt_float(item.get("tradeValue"))
        if to is None and vol is not None and last is not None:
            to = vol * last
        if to is not None and to > 0:
            total_to += to
        if suffix == ".TW":
            has_tse = True
        else:
            has_otc = True
        rows.append({
            "code": bare,
            "symbol": f"{bare}{suffix}",
            "name": name or f"{bare}{suffix}",
            "assetClass": asset_class,
            "securityType": security_type,
            "currency": currency,
            "mic": "XTAI" if suffix == ".TW" else "ROCO",
            "close": last,
            "open": _opt_float(item.get("openPrice")),
            "high": _opt_float(item.get("highPrice")),
            "low": _opt_float(item.get("lowPrice")),
            "prevClose": prev,
            "change": chg,
            "changePercent": pct,
            "volume": vol,
            "turnover": to,
        })
    complete = bool(tse_date and otc_date and tse_date == otc_date and has_tse and has_otc)
    return {
        "date": latest_date,
        "rows": rows,
        "marketTurnover": total_to if total_to > 0 else None,
        "complete": complete,
    }


def apply_tw_mis_quote(
    target: dict[str, Any],
    mis_q: dict[str, Any],
    *,
    issued_shares: int | float | None = None,
    include_ohlc: bool = False,
) -> None:
    """Overlay an authoritative MIS live quote while keeping price, chg, volume, turnover, and cap coherent."""
    last_px = _opt_float(mis_q.get("last"))
    prev_px = _opt_float(mis_q.get("prevClose"))
    price_updated = False
    if last_px is not None and last_px > 0:
        target["last"] = last_px
        price_updated = True
    if prev_px is not None and prev_px > 0:
        target["prev"] = prev_px
    if mis_q.get("change") is not None:
        target["chg"] = round(float(mis_q["change"]), 6)
    elif target.get("last") is not None and target.get("prev") is not None and float(target["prev"]) > 0:
        target["chg"] = round(float(target["last"]) - float(target["prev"]), 6)
    if mis_q.get("changePercent") is not None:
        target["pct"] = round(float(mis_q["changePercent"]), 2)
    elif target.get("last") is not None and target.get("prev") is not None and float(target["prev"]) > 0:
        target["pct"] = round((float(target["last"]) / float(target["prev"]) - 1.0) * 100.0, 2)
    if include_ohlc:
        for fk in ("open", "high", "low"):
            mv = _opt_float(mis_q.get(fk))
            if mv is not None and mv > 0:
                target[fk] = mv
    mis_vol = _opt_float(mis_q.get("volume"))
    if mis_vol is not None:
        target["volume"] = mis_vol
        if target.get("last") is not None and float(target["last"]) > 0:
            target["turnover"] = float(mis_vol) * float(target["last"])
        else:
            target["turnover"] = None
    elif price_updated and target.get("volume") is not None and target.get("last") is not None:
        target["turnover"] = float(target["volume"]) * float(target["last"])
    if issued_shares and issued_shares > 0 and target.get("last") is not None and float(target["last"]) > 0:
        target["cap"] = float(target["last"]) * float(issued_shares)
        target["marketCap"] = target["cap"]


def build_tw_board_rows(
    raw_rows: list[dict[str, Any]],
    *,
    identity: Any,
    company_meta: dict[str, dict[str, Any]],
    valuations: dict[str, dict[str, float | None]],
    translate_industry: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Assemble standardized Board rows + canonical treemap groups from normalized TW EOD/MIS/Fugle rows."""
    rows: list[dict[str, Any]] = []
    ind_updates: dict[str, str] = {}
    for raw in raw_rows:
        symbol = str(raw.get("symbol") or "").strip().upper()
        if not symbol:
            continue
        last = _opt_float(raw.get("last") if raw.get("last") is not None else raw.get("close"))
        prev = _opt_float(raw.get("prev") if raw.get("prev") is not None else raw.get("prevClose"))
        pct = _opt_float(raw.get("pct") if raw.get("pct") is not None else raw.get("changePercent"))
        if pct is None and last is not None and prev is not None and prev > 0:
            pct = round((last / prev - 1.0) * 100.0, 2)
        vol = _opt_float(raw.get("volume"))
        to = _opt_float(raw.get("turnover"))
        if to is None and vol is not None and last is not None and last > 0:
            to = vol * last

        meta = company_meta.get(symbol) or {}
        val = valuations.get(symbol) or {}
        ccy = str(raw.get("currency") or meta.get("currency") or "TWD")
        asset_class = str(raw.get("assetClass") or meta.get("assetClass") or "equity")
        iid = raw.get("instrumentId") or (identity.find_code("TW", symbol) if identity is not None else None)
        raw_ind = str(raw.get("rawIndustry") or raw.get("industry") or meta.get("industry") or "").strip()
        if not raw_ind and asset_class == "fund":
            raw_ind = _TW_ETF_GROUP
        if iid and raw_ind:
            ind_updates[iid] = raw_ind
        disp_ind = (t(raw_ind) if (raw_ind and translate_industry) else raw_ind) or ""

        issued_shares = meta.get("issuedShares")
        cap = (
            float(last) * float(issued_shares)
            if (last is not None and last > 0 and issued_shares is not None and issued_shares > 0)
            else _opt_float(raw.get("cap"))
        )
        pe = _opt_float(val.get("pe")) if val.get("pe") is not None else _opt_float(raw.get("pe"))
        pb = _opt_float(val.get("pb")) if val.get("pb") is not None else _opt_float(raw.get("pb"))
        dy = _opt_float(val.get("dy")) if val.get("dy") is not None else _opt_float(raw.get("dy"))
        name = str(raw.get("name") or meta.get("name") or symbol).strip() or symbol

        rows.append({
            "instrumentId": iid,
            "code": symbol,
            "symbol": symbol,
            "name": name,
            "market": "TW",
            "venue": "TW",
            "ccy": ccy,
            "assetClass": asset_class,
            "dp": 2,
            "last": last,
            "prev": prev,
            "pct": round(pct, 2) if pct is not None else None,
            "open": _opt_float(raw.get("open")),
            "high": _opt_float(raw.get("high")),
            "low": _opt_float(raw.get("low")),
            "volume": vol,
            "turnover": to,
            "cap": cap,
            "marketCap": cap,
            "pe": pe,
            "pb": pb,
            "dy": dy,
            "industry": disp_ind,
            "rawIndustry": raw_ind,
        })

    if ind_updates and identity is not None:
        identity.set_industries(ind_updates)

    rows.sort(key=lambda r: -(r.get("turnover") or 0.0))
    map_groups = _build_map_groups(
        rows, weight_key="turnover", market="tw", is_crypto=False, localize_default=translate_industry
    )
    return rows, map_groups


class TwEquitiesService:
    """Taiwan equities board service orchestrating 3-state coherent snapshots, MIS live core, valuations & insti flow."""

    def __init__(self, board: Any) -> None:
        self.board = board
        self._meta_at: float = 0.0
        self._val_at: float = 0.0
        self._eod_at: float = 0.0
        self._last_eod_bundle: dict[str, Any] | None = None
        self._meta_lock = asyncio.Lock()
        self._val_lock = asyncio.Lock()

    def _twse_source(self) -> Any | None:
        b = self.board
        if not b._source_enabled("twse"):
            return None
        entry = b.market.registry.entries.get("twse")
        return entry.source if entry is not None else None

    def _fugle_source(self) -> Any | None:
        b = self.board
        if not b._source_enabled("fugle"):
            return None
        entry = b.market.registry.entries.get("fugle")
        if entry is None or not b.market.registry.usable(entry):
            return None
        return entry.source

    async def _ensure_company_meta(self, twse_src: Any, *, ttl_seconds: float = 21600.0, force: bool = False) -> dict[str, dict[str, Any]]:
        b = self.board
        cached_src_meta = twse_src.company_meta()
        if cached_src_meta:
            b._tw_company_meta.update(cached_src_meta)
        now_m = time.monotonic()
        if not force and b._tw_company_meta and (now_m - self._meta_at) < ttl_seconds:
            return b._tw_company_meta
        async with self._meta_lock:
            now_m = time.monotonic()
            if not force and b._tw_company_meta and (now_m - self._meta_at) < ttl_seconds:
                return b._tw_company_meta
            res = await asyncio.gather(
                twse_src.fetch_twse_companies(),
                twse_src.fetch_tpex_companies(),
                return_exceptions=True,
            )
            merged: dict[str, dict[str, Any]] = dict(b._tw_company_meta)
            for part in res:
                if isinstance(part, dict):
                    for comp in part.values():
                        sym = str(comp.get("symbol") or "").upper()
                        if sym:
                            merged[sym] = comp
            if merged:
                b._tw_company_meta = merged
                self._meta_at = time.monotonic()
            return b._tw_company_meta

    async def _ensure_valuations(self, twse_src: Any, *, ttl_seconds: float = 900.0, force: bool = False) -> dict[str, dict[str, float | None]]:
        b = self.board
        now_m = time.monotonic()
        if not force and b._tw_valuations and (now_m - self._val_at) < ttl_seconds:
            return b._tw_valuations
        async with self._val_lock:
            now_m = time.monotonic()
            if not force and b._tw_valuations and (now_m - self._val_at) < ttl_seconds:
                return b._tw_valuations
            res = await asyncio.gather(
                twse_src.fetch_twse_valuation(),
                twse_src.fetch_tpex_valuation(),
                return_exceptions=True,
            )
            merged: dict[str, dict[str, float | None]] = dict(b._tw_valuations)
            updated = False
            for part in res:
                if isinstance(part, tuple) and len(part) == 2 and isinstance(part[1], dict):
                    merged.update(part[1])
                    updated = True
            if updated:
                b._tw_valuations = merged
                self._val_at = time.monotonic()
            return b._tw_valuations

    async def _try_paid_fugle_snapshot(self, twse_src: Any | None) -> dict[str, Any] | None:
        fugle = self._fugle_source()
        if fugle is None or not getattr(fugle, "key_configured", False):
            return None
        try:
            digest = getattr(fugle, "secret_digest", None)
            support_map = getattr(fugle, "_snapshot_support", None)
            known_supported = bool(digest and isinstance(support_map, dict) and support_map.get(digest) is True)
            if known_supported:
                tse_res, otc_res = await asyncio.gather(
                    fugle.fetch_snapshot_quotes("TSE"),
                    fugle.fetch_snapshot_quotes("OTC"),
                    return_exceptions=True,
                )
                tse_rows = tse_res if isinstance(tse_res, list) else None
                otc_rows = otc_res if isinstance(otc_res, list) else None
            else:
                # Fetch TSE once: doubles as the paid-plan probe (caches 403 locally on free keys without a double call).
                tse_rows = await fugle.fetch_snapshot_quotes("TSE")
                if not isinstance(tse_rows, list) or not tse_rows:
                    return None
                otc_rows = await fugle.fetch_snapshot_quotes("OTC")
            if not isinstance(tse_rows, list) or not tse_rows or not isinstance(otc_rows, list) or not otc_rows:
                return None
        except (MarketError, OSError, TimeoutError, ValueError, RuntimeError):
            return None
        parsed = await in_worker(parse_fugle_snapshot_rows, tse_rows, otc_rows)
        if not parsed.get("rows") or not parsed.get("complete"):
            return None
        if twse_src is not None:
            await asyncio.gather(
                self._ensure_company_meta(twse_src),
                self._ensure_valuations(twse_src),
                return_exceptions=True,
            )
        rows, map_groups = await in_worker(
            build_tw_board_rows,
            parsed["rows"],
            identity=self.board.market.identity,
            company_meta=self.board._tw_company_meta,
            valuations=self.board._tw_valuations,
        )
        return {
            "total": len(rows),
            "rows": rows,
            "mapGroups": map_groups,
            "snapshotMode": "live_full",
            "tradeDate": parsed.get("date"),
            "settledExchanges": ["TWSE", "TPEx"],
            "indices": {},
            "marketTurnover": parsed.get("marketTurnover"),
        }

    async def _fetch_eod_bundle(self, twse_src: Any, *, force: bool = False) -> dict[str, Any]:
        """Fetch coherent full-market EOD snapshot (TWSE MI_INDEX + TPEx quotes + valuations + company meta).

        Preserves any existing full-market ``eod_full``/``live_full`` snapshot in ``board._tw_eod_snapshot``
        for Screener & Watchlists during daily ``eod_partial`` settling windows, while returning the
        current coherent bundle (including ``eod_partial``) to ``TwPage``.
        """
        b = self.board
        cached_bundle = (
            self._last_eod_bundle
            if (self._last_eod_bundle and self._last_eod_bundle.get("rows"))
            else (b._tw_eod_snapshot if b._tw_eod_snapshot.get("rows") else None)
        )
        last_mode = (cached_bundle or {}).get("snapshotMode")
        last_date = (cached_bundle or {}).get("tradeDate")
        expected_day = tw_expected_trade_day()
        if last_mode == "eod_partial" or (last_date and last_date < expected_day):
            eod_ttl = 45.0
        elif b._market_is_open("tw"):
            eod_ttl = 60.0
        else:
            eod_ttl = 180.0
        if not force and cached_bundle is not None and (time.monotonic() - self._eod_at) < eod_ttl:
            return cached_bundle

        mi_res, tpex_res, _meta, _vals = await asyncio.gather(
            twse_src.fetch_mi_index(),
            twse_src.fetch_tpex_quotes(),
            self._ensure_company_meta(twse_src, force=force),
            self._ensure_valuations(twse_src, force=force),
            return_exceptions=True,
        )
        mi_idx = mi_res if isinstance(mi_res, dict) else None
        tpex_q = tpex_res if isinstance(tpex_res, dict) else None

        if mi_idx is None and tpex_q is None:
            first_err = mi_res if isinstance(mi_res, Exception) else (tpex_res if isinstance(tpex_res, Exception) else None)
            if first_err is not None:
                raise first_err
            raise MarketError("source_unavailable", t("Empty Taiwan market snapshot"))

        coherent = await in_worker(resolve_eod_coherence, mi_idx, tpex_q)
        if not coherent["rows"]:
            if cached_bundle is not None:
                return cached_bundle
            raise MarketError("source_unavailable", t("Empty Taiwan market snapshot"))

        rows, map_groups = await in_worker(
            build_tw_board_rows,
            coherent["rows"],
            identity=b.market.identity,
            company_meta=b._tw_company_meta,
            valuations=b._tw_valuations,
        )
        snap = {
            "total": len(rows),
            "rows": rows,
            "mapGroups": map_groups,
            "snapshotMode": coherent["mode"],
            "tradeDate": coherent["tradeDate"],
            "settledExchanges": coherent["settledExchanges"],
            "indices": coherent["indices"],
            "marketTurnover": coherent["marketTurnover"],
        }
        self._last_eod_bundle = snap
        self._eod_at = time.monotonic()
        has_existing_full = (
            bool(b._tw_eod_snapshot.get("rows"))
            and b._tw_eod_snapshot.get("snapshotMode") in ("eod_full", "live_full")
        )
        if snap["snapshotMode"] == "eod_full" or not has_existing_full:
            b._tw_eod_snapshot = snap
        return snap

    async def _fetch_live_core_snapshot(
        self,
        twse_src: Any,
        expected_day: str,
        eod_rows: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        """Poll ~120 liquid core TWSE+TPEx stocks via 3x<=50 MIS batches, keeping only ``d == expected_day``."""
        b = self.board
        core_syms = select_core_120_symbols(eod_rows)
        mis_map = await twse_src.fetch_mis_quotes(core_syms)
        if not mis_map:
            return None

        eod_by_sym = {str(r.get("symbol") or "").upper(): r for r in eod_rows}
        day_rows: list[dict[str, Any]] = []
        total_to = 0.0
        for sym in core_syms:
            parsed = mis_map.get(sym)
            if not parsed:
                continue
            if parsed.get("date") != expected_day:
                continue
            last = _opt_float(parsed.get("last"))
            prev = _opt_float(parsed.get("prevClose"))
            pct_raw = parsed.get("changePercent")
            pct = round(float(pct_raw), 2) if pct_raw is not None else None
            vol = _opt_float(parsed.get("volume"))
            to = (vol * last) if (vol is not None and last is not None and last > 0) else None
            if to is not None and to > 0:
                total_to += to
            eod_ref = eod_by_sym.get(sym) or {}
            classified = classify_tw_security(sym, parsed.get("name") or eod_ref.get("name"))
            asset_class = classified[0] if classified else eod_ref.get("assetClass") or "equity"
            currency = classified[2] if classified else eod_ref.get("ccy") or "TWD"
            day_rows.append({
                "symbol": sym,
                "name": eod_ref.get("name") or parsed.get("name") or sym,
                "assetClass": asset_class,
                "currency": currency,
                "last": last,
                "prevClose": prev,
                "changePercent": pct,
                "open": _opt_float(parsed.get("open")),
                "high": _opt_float(parsed.get("high")),
                "low": _opt_float(parsed.get("low")),
                "volume": vol,
                "turnover": to,
                "industry": eod_ref.get("rawIndustry") or eod_ref.get("industry"),
            })
        if not day_rows:
            return None

        rows, map_groups = await in_worker(
            build_tw_board_rows,
            day_rows,
            identity=b.market.identity,
            company_meta=b._tw_company_meta,
            valuations=b._tw_valuations,
        )
        return {
            "total": len(rows),
            "rows": rows,
            "mapGroups": map_groups,
            "snapshotMode": "live_core",
            "tradeDate": expected_day,
            "settledExchanges": [],
            "indices": {},
            "marketTurnover": total_to if total_to > 0 else None,
        }

    async def refresh_tw_snapshot_if_stale(
        self,
        *,
        ttl_seconds: float | None = None,
        wait: bool = False,
        force: bool = False,
        timeout: float | None = 15.0,
    ) -> bool:
        """Refresh the TW board overview snapshot using the 3-state coherent date model."""
        b = self.board
        twse_src = self._twse_source()
        fugle_src = self._fugle_source()
        if twse_src is None and fugle_src is None:
            return False

        eff_ttl = ttl_seconds
        if eff_ttl is None:
            mode = b._tw_snapshot.get("snapshotMode")
            if mode == "live_full":
                eff_ttl = 5.0
            elif mode == "live_core" or b._market_is_open("tw"):
                eff_ttl = 18.0
            elif mode == "eod_partial":
                eff_ttl = 30.0
            else:
                eff_ttl = 60.0

        async def _fetch() -> None:
            # State 1: Optional paid Fugle full-market live snapshot (~2,400 stocks)
            paid_snap = await self._try_paid_fugle_snapshot(twse_src)
            if paid_snap is not None:
                b._tw_snapshot = paid_snap
                b._tw_eod_snapshot = paid_snap
                self._last_eod_bundle = paid_snap
                return

            if twse_src is None:
                raise MarketError("source_unavailable", t("TWSE / TPEx source is disabled"))

            expected_day = tw_expected_trade_day()
            eod_snap: dict[str, Any] | None = None
            eod_err: Exception | None = None
            try:
                eod_snap = await self._fetch_eod_bundle(twse_src, force=force)
            except (MarketError, OSError, TimeoutError, ValueError, RuntimeError) as exc:
                eod_err = exc
                if self._last_eod_bundle and self._last_eod_bundle.get("rows"):
                    eod_snap = self._last_eod_bundle
                elif b._tw_eod_snapshot.get("rows"):
                    eod_snap = b._tw_eod_snapshot

            eod_date = (eod_snap or {}).get("tradeDate")
            # State 2: Official EOD table settled for expected_day (eod_full or eod_partial)
            if eod_snap and eod_date and eod_date >= expected_day:
                b._tw_snapshot = eod_snap
                return

            # State 3: Intraday / post-close settling (09:00–14:30 TST) -> Core 120 MIS live
            try:
                core_snap = await self._fetch_live_core_snapshot(
                    twse_src,
                    expected_day,
                    (eod_snap or {}).get("rows") or [],
                )
                if core_snap is not None:
                    b._tw_snapshot = core_snap
                    return
            except (MarketError, OSError, TimeoutError, ValueError, RuntimeError) as exc:
                if eod_snap is None and eod_err is None:
                    eod_err = exc

            # Clean coherent fallback to latest EOD snapshot (still single coherent date, never mixed)
            if eod_snap is not None and eod_snap.get("rows"):
                b._tw_snapshot = eod_snap
                return
            if eod_err is not None:
                raise eod_err
            raise MarketError("source_unavailable", t("Empty Taiwan market snapshot"))

        return await b._run_refresh("tw_snapshot", eff_ttl, _fetch, wait=wait, force=force, timeout=timeout)

    async def refresh_tw_screener_snapshot_if_stale(
        self,
        *,
        ttl_seconds: float = 60.0,
        wait: bool = False,
        force: bool = False,
        timeout: float | None = 12.0,
    ) -> bool:
        """Refresh the coherent full-market TW snapshot for Screener & Watchlists (NEVER 120-stock core subset)."""
        b = self.board
        twse_src = self._twse_source()
        fugle_src = self._fugle_source()
        if twse_src is None and fugle_src is None:
            return False

        async def _fetch() -> None:
            paid_snap = await self._try_paid_fugle_snapshot(twse_src)
            if paid_snap is not None:
                b._tw_eod_snapshot = paid_snap
                return
            if twse_src is None:
                raise MarketError("source_unavailable", t("TWSE / TPEx source is disabled"))
            await self._fetch_eod_bundle(twse_src, force=force)

        return await b._run_refresh("tw_screener_snapshot", ttl_seconds, _fetch, wait=wait, force=force, timeout=timeout)

    async def refresh_tw_institutional_if_stale(
        self,
        *,
        ttl_seconds: float | None = None,
        wait: bool = False,
        force: bool = False,
        timeout: float | None = 8.0,
    ) -> bool:
        """Refresh Three Major Institutional Investors (TWSE BFI82U + TPEx tpex_3insti_summary) with 3-step merge."""
        b = self.board
        twse_src = self._twse_source()
        if twse_src is None:
            return False

        eff_ttl = ttl_seconds
        if eff_ttl is None:
            flow = b._tw_insti_flow
            expected_day = tw_expected_trade_day()
            if (
                not isinstance(flow, dict)
                or flow.get("scope") != "combined"
                or str(flow.get("asOfDate") or "") < expected_day
            ):
                eff_ttl = 60.0
            else:
                eff_ttl = 300.0

        async def _fetch() -> None:
            twse_res, tpex_res = await asyncio.gather(
                twse_src.fetch_twse_institutional(),
                twse_src.fetch_tpex_institutional(),
                return_exceptions=True,
            )
            twse_flow = twse_res if isinstance(twse_res, dict) else None
            tpex_flow = tpex_res if isinstance(tpex_res, dict) else None
            merged = merge_institutional_flow(twse_flow, tpex_flow, b._tw_insti_flow)
            if merged is not None:
                b._tw_insti_flow = merged
                return
            first_err = twse_res if isinstance(twse_res, Exception) else (tpex_res if isinstance(tpex_res, Exception) else None)
            if first_err is not None:
                raise first_err

        return await b._run_refresh("tw_institutional", eff_ttl, _fetch, wait=wait, force=force, timeout=timeout)

    async def fetch_mis_quotes_safe(self, symbols: list[str]) -> dict[str, dict[str, Any]]:
        """Best-effort MIS live quote fetch for a list of canonical TW symbols."""
        twse_src = self._twse_source()
        if twse_src is None or not symbols:
            return {}
        try:
            return await asyncio.wait_for(twse_src.fetch_mis_quotes(symbols), timeout=6.0)
        except (MarketError, OSError, TimeoutError, ValueError, RuntimeError) as exc:
            logger.debug("TW MIS batch quote failed for %s: %s", symbols[:5], exc)
            return {}

    def record_tpex_mis_sample(self, parsed: dict[str, Any] | None) -> dict[str, Any]:
        """Accumulate intraday ``^TPEX`` MIS samples for the active Taipei trading day."""
        buf = self.board._tpex_intraday_samples
        if isinstance(parsed, dict):
            trade_date = str(parsed.get("date") or "") or tw_expected_trade_day()
            last = _opt_float(parsed.get("last"))
            prev = _opt_float(parsed.get("prevClose"))
            if buf.get("date") and buf["date"] != trade_date:
                buf["points"] = []
                buf["prev"] = None
            buf["date"] = trade_date
            if prev is not None and prev > 0:
                buf["prev"] = prev
            if last is not None and last > 0:
                ts_ns = parsed.get("asOfNs") or now_ns()
                ts_iso = iso_of_ns(int(ts_ns))
                pts: list[dict[str, Any]] = buf.setdefault("points", [])
                if not pts or pts[-1]["t"] != ts_iso:
                    pts.append({"t": ts_iso, "c": last, "v": 0.0})
                    if len(pts) > 300:
                        del pts[:-300]
                elif pts[-1]["c"] != last:
                    pts[-1]["c"] = last
        pts_out = list(buf.get("points") or [])
        return {
            "date": buf.get("date"),
            "prev": buf.get("prev"),
            "points": pts_out,
            "spark": [p["c"] for p in pts_out],
        }

    async def enrich_detail_instrument(self, rec: dict[str, Any], inst: dict[str, Any]) -> dict[str, Any] | None:
        """Overlay MIS live quote + official TWSE/TPEx PE/PB/DY/cap onto a TW Instrument Detail payload."""
        b = self.board
        sym = str(rec.get("symbol") or "").upper()
        if not sym:
            return None
        twse_src = self._twse_source()
        if twse_src is not None:
            tasks: list[Any] = [self.fetch_mis_quotes_safe([sym])]
            if not b._tw_valuations and rec.get("assetClass") != "index":
                tasks.append(self._ensure_valuations(twse_src))
            if not b._tw_company_meta and rec.get("assetClass") != "index":
                tasks.append(self._ensure_company_meta(twse_src))
            res = await asyncio.gather(*tasks, return_exceptions=True)
            mis_map = res[0] if isinstance(res[0], dict) else {}
        else:
            mis_map = {}

        # 1. Base snapshot / cached EOD row + official valuations + exact issued-shares market cap
        snap_match = next(
            (r for r in (b._tw_eod_snapshot.get("rows") or b._tw_snapshot.get("rows") or ())
             if str(r.get("symbol") or "").upper() == sym),
            None,
        )
        if snap_match:
            for fk in ("last", "prev", "pct", "open", "high", "low", "volume", "turnover", "pe", "pb", "dy", "cap", "marketCap"):
                if snap_match.get(fk) is not None and inst.get(fk) is None:
                    inst[fk] = snap_match[fk]
            snap_ind = snap_match.get("rawIndustry") or snap_match.get("industry")
            if snap_ind and not inst.get("industry"):
                inst["industry"] = t(str(snap_ind))

        val = b._tw_valuations.get(sym) or {}
        for fk in ("pe", "pb", "dy"):
            if val.get(fk) is not None and inst.get(fk) is None:
                inst[fk] = val[fk]

        meta = b._tw_company_meta.get(sym) or {}
        if meta.get("industry") and not inst.get("industry"):
            inst["industry"] = t(meta["industry"])

        issued = meta.get("issuedShares")

        # 2. Authoritative MIS live quote overlay (overwrites volume, recomputes chg/turnover/cap coherently)
        mis_q = mis_map.get(sym)
        if mis_q:
            apply_tw_mis_quote(inst, mis_q, issued_shares=issued, include_ohlc=True)
        elif inst.get("cap") is None and issued and inst.get("last") is not None and float(inst["last"]) > 0:
            inst["cap"] = float(inst["last"]) * float(issued)
            inst["marketCap"] = inst["cap"]

        return mis_q


__all__ = [
    "TwEquitiesService",
    "apply_tw_mis_quote",
    "build_tw_board_rows",
    "filter_liquid_tw_movers",
    "merge_institutional_flow",
    "parse_fugle_snapshot_rows",
    "resolve_eod_coherence",
    "select_core_120_symbols",
    "tw_expected_trade_day",
]
