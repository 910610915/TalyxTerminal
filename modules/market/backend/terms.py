"""Trading terms per exact instrument (``instruments.terms``).

Crypto terms come from the venue's own market list through the source that
serves the contract (fees, size rules, quantity unit, multiplier, tick). Stocks
carry Market's dated rules for US and A-share listings (order size, settlement,
taxes, an overridable commission assumption). With series plus start/end, each
daily session's raw and adjusted prices are frozen together with the exact
coordinate between them: Market stores raw prices and adjusts on read from the
corporate actions it holds, so the scale of a session is the product of the
adjustment steps after it, not a fit. Whatever is not known stays null and
``unavailable`` says why; nothing is estimated.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from functools import lru_cache
from itertools import repeat
from operator import attrgetter
from zoneinfo import ZoneInfo

import numpy as np
import orjson
from talyx_sdk.i18n import t

from vocabulary.instruments import MarketInstrument, MarketSeries, ohlcv_series

from . import bars, calendars
from .common import MarketError, now_ns
from .data import READ_REQUEST_LIMIT, _problem_error, _rebase
from .routing import in_worker
from .sources.hkex import URL as HKEX_LIST
from .sources.precious import precious_fx_terms
from .sources.tw_industries import classify_tw_security
from .store import DocumentStore, SeriesKey

RULES = "https://www.sse.com.cn/lawandrules/sselawsrules2025/fund/trading/c/c_20260424_10817739.shtml"
TAX = "https://shanxi.chinatax.gov.cn/web/detail/sx-11400-545-1780448"
COMMISSION = "https://www.interactivebrokers.com/en/pricing/commissions-stocks.php"
US_TICK_RELIEF = "https://www.sec.gov/files/rules/exorders/2026/34-105656.pdf"
TW_RULES = "https://twse-regulation.twse.com.tw/TW/int/law01.aspx?FLCODE=FL007036"
TW_TAX = "https://law.moj.gov.tw/LawClass/LawAll.aspx?pcode=G0340044"
VERSION = "equity-rules-2026-12-25-v8"
FIELDS = ("fees", "minQuantity", "quantityIncrement", "quantityUnit", "contractMultiplier", "priceIncrement")
HK_SPREADS = "https://www.hkex.com.hk/Services/Circulars-and-Notices/Participant-and-Members-Circulars/SEHK/2026/20260731_LSD_046_2026"
# Minimum price steps by price, the one place for them.
# US, Regulation NMS Rule 612: $0.01 at $1.00 and above, $0.0001 below; SEC release 34-105656 keeps this regime
# through the first business day of November 2027 (US_TICK_RELIEF); after it, stocks with narrow quoted spreads may trade
# in $0.005 steps, which this does not tell apart yet, so $0.01 stays (a coarser step never makes a price unreachable).
# Hong Kong, HKEX Second Schedule spread tables:
# - Part A ("01"): Stocks, REITs, closed-end investment companies, DRs — three historical phases:
#   * Before 2025-08-04: original Part A (10-20 HKD -> 0.02; 20-100 HKD -> 0.05; 0.50-10 HKD -> 0.01)
#   * 2025-08-04..2026-08-02 (Phase 1): 10-20 HKD -> 0.01; 20-50 HKD -> 0.02
#   * From 2026-08-03 (Phase 2, LSD 046 2026): 0.25-10 HKD -> 0.005
# - Part B ("03"): Debt securities & fixed-income/money-market ETPs — uniform 0.05
# - Part D ("05"): Exchange Traded Products (ETFs & L&I products) from 2020-06-01 (before that, Part A pre-Phase 1).
# "from 0.01 to ...", then "over" each bound "up to" the next, so a price on a bound takes the lower band's step.
_HK_PART_A_PRE = (
    (Decimal("0.25"), Decimal("0.001")), (Decimal("0.5"), Decimal("0.005")), (Decimal("10"), Decimal("0.01")),
    (Decimal("20"), Decimal("0.02")), (Decimal("100"), Decimal("0.05")), (Decimal("200"), Decimal("0.1")),
    (Decimal("500"), Decimal("0.2")), (Decimal("1000"), Decimal("0.5")), (Decimal("2000"), Decimal("1")),
    (Decimal("5000"), Decimal("2")), (Decimal("9995"), Decimal("5")),
)
_HK_PART_A_P1 = (
    (Decimal("0.25"), Decimal("0.001")), (Decimal("0.5"), Decimal("0.005")), (Decimal("10"), Decimal("0.01")),
    (Decimal("20"), Decimal("0.01")), (Decimal("50"), Decimal("0.02")), (Decimal("100"), Decimal("0.05")),
    (Decimal("200"), Decimal("0.1")), (Decimal("500"), Decimal("0.2")), (Decimal("1000"), Decimal("0.5")),
    (Decimal("2000"), Decimal("1")), (Decimal("5000"), Decimal("2")), (Decimal("9995"), Decimal("5")),
)
_HK_PART_A_P2 = (
    (Decimal("0.25"), Decimal("0.001")), (Decimal("10"), Decimal("0.005")), (Decimal("20"), Decimal("0.01")),
    (Decimal("50"), Decimal("0.02")), (Decimal("100"), Decimal("0.05")), (Decimal("200"), Decimal("0.1")),
    (Decimal("500"), Decimal("0.2")), (Decimal("1000"), Decimal("0.5")), (Decimal("2000"), Decimal("1")),
    (Decimal("5000"), Decimal("2")), (Decimal("9995"), Decimal("5")),
)
_HK_PART_D = (
    (Decimal("1"), Decimal("0.001")), (Decimal("5"), Decimal("0.002")), (Decimal("10"), Decimal("0.005")),
    (Decimal("20"), Decimal("0.01")), (Decimal("100"), Decimal("0.02")), (Decimal("200"), Decimal("0.05")),
    (Decimal("500"), Decimal("0.1")), (Decimal("1000"), Decimal("0.2")), (Decimal("2000"), Decimal("0.5")),
    (Decimal("9999"), Decimal("1")),
)
_HK_PART_A_P1_START = "2025-08-04"
_HK_PART_A_P2_START = "2026-08-03"
_HK_PART_D_START = "2020-06-01"
_HK_PART_A_P1_DT = np.datetime64(_HK_PART_A_P1_START, "D")
_HK_PART_A_P2_DT = np.datetime64(_HK_PART_A_P2_START, "D")
_HK_PART_D_DT = np.datetime64(_HK_PART_D_START, "D")

# Taiwan (TWSE / TPEx Operating Rules Art. 62): left-closed right-open [lo, hi) (inclusiveUpper=False).
# Phase 1 (2005-03-01..2027-07-04): <10: 0.01, <50: 0.05, <100: 0.1, <500: 0.5, <1000: 1, >=1000: 5.
# Phase 2 (from 2027-07-05): >=500: 1 (1000+ lowered from 5 to 1).
# ETF / REIT / ETN: <50: 0.01, >=50: 0.05.
_TW_STOCK_P1 = (
    (Decimal("10"), Decimal("0.01")), (Decimal("50"), Decimal("0.05")), (Decimal("100"), Decimal("0.1")),
    (Decimal("500"), Decimal("0.5")), (Decimal("1000"), Decimal("1")), (Decimal("999999"), Decimal("5")),
)
_TW_STOCK_P2 = (
    (Decimal("10"), Decimal("0.01")), (Decimal("50"), Decimal("0.05")), (Decimal("100"), Decimal("0.1")),
    (Decimal("500"), Decimal("0.5")), (Decimal("999999"), Decimal("1")),
)
_TW_ETF = (
    (Decimal("50"), Decimal("0.01")), (Decimal("999999"), Decimal("0.05")),
)
_TW_STOCK_NEW_START = "2027-07-05"
_TW_STOCK_NEW_DT = np.datetime64(_TW_STOCK_NEW_START, "D")
_TW_10PCT_START = "2015-06-01"
_TW_10PCT_DT = np.datetime64(_TW_10PCT_START, "D")


def _compile_spread_table(table: tuple[tuple[Decimal, Decimal], ...]) -> tuple[np.ndarray, np.ndarray, tuple[str, ...]]:
    bounds = np.asarray([float(bound) for bound, _ in table], dtype=np.float64)
    steps_f = np.asarray([float(step) for _, step in table], dtype=np.float64)
    steps_s = tuple(str(step) for _, step in table)
    return bounds, steps_f, steps_s


_HK_PART_A_PRE_VEC = _compile_spread_table(_HK_PART_A_PRE)
_HK_PART_A_P1_VEC = _compile_spread_table(_HK_PART_A_P1)
_HK_PART_A_P2_VEC = _compile_spread_table(_HK_PART_A_P2)
_HK_PART_D_VEC = _compile_spread_table(_HK_PART_D)
_TW_STOCK_P1_VEC = _compile_spread_table(_TW_STOCK_P1)
_TW_STOCK_P2_VEC = _compile_spread_table(_TW_STOCK_P2)
_TW_ETF_VEC = _compile_spread_table(_TW_ETF)
_IDENTITY_PRICE_MAP = {"scale": "1", "offset": "0", "maxError": "0"}


def _tick_bands(table: tuple[tuple[Decimal, Decimal], ...]) -> list[dict[str, str | None]]:
    return [
        {"upTo": None if i == len(table) - 1 else str(bound), "increment": str(step)}
        for i, (bound, step) in enumerate(table)
    ]


def resolve_hk_spread_table(record: dict, board: dict | None = None) -> str:
    """Resolve HKEX spread table code consistently across ``hk_terms`` and session ticks.

    REITs and closed-end investment companies carry ``assetClass="fund"`` in Market but trade
    under HKEX Second Schedule Part A (``"01"``), never Part D (``"05"``).
    """
    if board and board.get("spreadTable"):
        return str(board["spreadTable"])
    sec = record.get("securityType")
    if sec in ("reit", "closed_end_fund", "common_stock", "depositary_receipt"):
        return "01"
    if record.get("assetClass") == "fund":
        return "05"
    return "01"


def resolve_tw_spread_table(record: dict) -> str:
    """Resolve Taiwan spread table: ``'etf'`` for funds (ETF/REIT/ETN), ``'stock'`` for equities."""
    return "etf" if record.get("assetClass") == "fund" else "stock"


def tick_schedule(market: str, spread_table: str | None = None, *, fixed_increment: str | None = None) -> list[dict]:
    """Build dated minimum-price-step schedule phases as Market's single source of truth.

    ``inclusiveUpper`` explicitly distinguishes US Reg NMS Rule 612 and Taiwan Operating Rules Art. 62
    (``< bound``, left-closed right-open ``inclusiveUpper=False``) from HKEX Second Schedule
    (``<= bound``, left-open right-closed ``inclusiveUpper=True``).
    """
    if market == "CN":
        return [
            {
                "effectiveFrom": None,
                "effectiveUntil": None,
                "inclusiveUpper": True,
                "bands": [{"upTo": None, "increment": fixed_increment or "0.01"}],
            }
        ]
    if market == "US":
        return [
            {
                "effectiveFrom": None,
                "effectiveUntil": None,
                "inclusiveUpper": False,
                "bands": [
                    {"upTo": "1", "increment": "0.0001"},
                    {"upTo": None, "increment": "0.01"},
                ],
            }
        ]
    if market == "TW":
        if (spread_table or "stock").strip().lower() == "etf":
            return [
                {
                    "effectiveFrom": None,
                    "effectiveUntil": None,
                    "inclusiveUpper": False,
                    "bands": _tick_bands(_TW_ETF),
                }
            ]
        return [
            {
                "effectiveFrom": None,
                "effectiveUntil": "2027-07-04",
                "inclusiveUpper": False,
                "bands": _tick_bands(_TW_STOCK_P1),
            },
            {
                "effectiveFrom": _TW_STOCK_NEW_START,
                "effectiveUntil": None,
                "inclusiveUpper": False,
                "bands": _tick_bands(_TW_STOCK_P2),
            },
        ]
    code = (spread_table or "01").strip().upper()
    if code in ("03", "3", "B", "PART B"):
        return [
            {
                "effectiveFrom": None,
                "effectiveUntil": None,
                "inclusiveUpper": True,
                "bands": [{"upTo": None, "increment": "0.05"}],
            }
        ]
    if code in ("05", "5", "D", "PART D"):
        return [
            {
                "effectiveFrom": None,
                "effectiveUntil": "2020-05-31",
                "inclusiveUpper": True,
                "bands": _tick_bands(_HK_PART_A_PRE),
            },
            {
                "effectiveFrom": _HK_PART_D_START,
                "effectiveUntil": None,
                "inclusiveUpper": True,
                "bands": _tick_bands(_HK_PART_D),
            },
        ]
    return [
        {
            "effectiveFrom": None,
            "effectiveUntil": "2025-08-03",
            "inclusiveUpper": True,
            "bands": _tick_bands(_HK_PART_A_PRE),
        },
        {
            "effectiveFrom": _HK_PART_A_P1_START,
            "effectiveUntil": "2026-08-02",
            "inclusiveUpper": True,
            "bands": _tick_bands(_HK_PART_A_P1),
        },
        {
            "effectiveFrom": _HK_PART_A_P2_START,
            "effectiveUntil": None,
            "inclusiveUpper": True,
            "bands": _tick_bands(_HK_PART_A_P2),
        },
    ]


def tick(market: str, price: float, day: str, spread_table: str | None = None) -> Decimal:
    """The minimum price step of a US, Hong Kong or Taiwan listing trading at ``price`` on ``day`` (ISO date)."""
    value = Decimal(_price(price))
    if market == "US":
        return Decimal("0.01") if value >= 1 else Decimal("0.0001")
    if market == "TW":
        if (spread_table or "stock").strip().lower() == "etf":
            return Decimal("0.01") if value < 50 else Decimal("0.05")
        table = _TW_STOCK_P2 if day >= _TW_STOCK_NEW_START else _TW_STOCK_P1
        return next((step for bound, step in table[:-1] if value < bound), table[-1][1])
    code = (spread_table or "01").strip().upper()
    if code in ("03", "3", "B", "PART B"):
        return Decimal("0.05")
    if code in ("05", "5", "D", "PART D"):
        if day >= _HK_PART_D_START:
            return next((step for bound, step in _HK_PART_D if value <= bound), _HK_PART_D[-1][1])
        table = _HK_PART_A_PRE
    elif day >= _HK_PART_A_P2_START:
        table = _HK_PART_A_P2
    elif day >= _HK_PART_A_P1_START:
        table = _HK_PART_A_P1
    else:
        table = _HK_PART_A_PRE
    return next((step for bound, step in table if value <= bound), table[-1][1])


def _lookup_table_vec(
    prices_r: np.ndarray,
    compiled: tuple[np.ndarray, np.ndarray, tuple[str, ...]],
    *,
    inclusive_upper: bool = True,
) -> tuple[np.ndarray, list[str]]:
    bounds, steps_f, steps_s = compiled
    side = "left" if inclusive_upper else "right"
    idx = np.minimum(np.searchsorted(bounds[:-1], prices_r, side=side) if not inclusive_upper else np.searchsorted(bounds, prices_r, side=side), len(bounds) - 1)
    return steps_f[idx], [steps_s[i] for i in idx.tolist()]


def tick_vec(
    market: str,
    prices: np.ndarray,
    days: np.ndarray,
    spread_table: str | None = None,
) -> tuple[np.ndarray, list[str]]:
    """Vectorized minimum price steps for US, Hong Kong or Taiwan listings, matching ``tick`` exactly."""
    prices_r = np.round(np.asarray(prices, dtype=np.float64), 9)
    n = len(prices_r)
    if n == 0:
        return np.empty(0, dtype=np.float64), []
    finite_mask = np.isfinite(prices_r)
    if not finite_mask.all():
        out_f = np.full(n, np.nan, dtype=np.float64)
        out_s: list[str] = [""] * n
        valid_pos = np.flatnonzero(finite_mask)
        if len(valid_pos):
            days_arr = days if isinstance(days, np.ndarray) else np.asarray(days)
            vf, vs = tick_vec(market, prices_r[valid_pos], days_arr[valid_pos], spread_table)
            out_f[valid_pos] = vf
            for p, text in zip(valid_pos.tolist(), vs, strict=True):
                out_s[p] = text
        return out_f, out_s
    if market == "US":
        ge1 = prices_r >= 1.0
        if ge1.all():
            return np.full(n, 0.01, dtype=np.float64), ["0.01"] * n
        if not ge1.any():
            return np.full(n, 0.0001, dtype=np.float64), ["0.0001"] * n
        return np.where(ge1, 0.01, 0.0001), ["0.01" if flag else "0.0001" for flag in ge1.tolist()]
    if market == "TW":
        if (spread_table or "stock").strip().lower() == "etf":
            return _lookup_table_vec(prices_r, _TW_ETF_VEC, inclusive_upper=False)
        days_d = days if isinstance(days, np.ndarray) and days.dtype == np.dtype("datetime64[D]") else np.asarray(days, dtype="datetime64[D]")
        mask_p2 = days_d >= _TW_STOCK_NEW_DT
        if mask_p2.all():
            return _lookup_table_vec(prices_r, _TW_STOCK_P2_VEC, inclusive_upper=False)
        if not mask_p2.any():
            return _lookup_table_vec(prices_r, _TW_STOCK_P1_VEC, inclusive_upper=False)
        out_f = np.empty(n, dtype=np.float64)
        out_s = [""] * n
        for mask, compiled in ((~mask_p2, _TW_STOCK_P1_VEC), (mask_p2, _TW_STOCK_P2_VEC)):
            pos = np.flatnonzero(mask)
            sf, ss = _lookup_table_vec(prices_r[pos], compiled, inclusive_upper=False)
            out_f[pos] = sf
            for p, text in zip(pos.tolist(), ss, strict=True):
                out_s[p] = text
        return out_f, out_s
    code = (spread_table or "01").strip().upper()
    if code in ("03", "3", "B", "PART B"):
        return np.full(n, 0.05, dtype=np.float64), ["0.05"] * n
    days_d = days if isinstance(days, np.ndarray) and days.dtype == np.dtype("datetime64[D]") else np.asarray(days, dtype="datetime64[D]")
    if code in ("05", "5", "D", "PART D"):
        mask_d = days_d >= _HK_PART_D_DT
        if mask_d.all():
            return _lookup_table_vec(prices_r, _HK_PART_D_VEC)
        if not mask_d.any():
            return _lookup_table_vec(prices_r, _HK_PART_A_PRE_VEC)
        out_f = np.empty(n, dtype=np.float64)
        out_s: list[str] = [""] * n
        for mask, compiled in ((mask_d, _HK_PART_D_VEC), (~mask_d, _HK_PART_A_PRE_VEC)):
            pos = np.flatnonzero(mask)
            sf, ss = _lookup_table_vec(prices_r[pos], compiled)
            out_f[pos] = sf
            for p, text in zip(pos.tolist(), ss, strict=True):
                out_s[p] = text
        return out_f, out_s
    # Part A ("01"): 3 historical phases
    mask_p2 = days_d >= _HK_PART_A_P2_DT
    if mask_p2.all():
        return _lookup_table_vec(prices_r, _HK_PART_A_P2_VEC)
    mask_p1 = (~mask_p2) & (days_d >= _HK_PART_A_P1_DT)
    mask_pre = (~mask_p2) & (~mask_p1)
    if mask_pre.all():
        return _lookup_table_vec(prices_r, _HK_PART_A_PRE_VEC)
    if mask_p1.all():
        return _lookup_table_vec(prices_r, _HK_PART_A_P1_VEC)
    out_f = np.empty(n, dtype=np.float64)
    out_s = [""] * n
    for mask, compiled in (
        (mask_pre, _HK_PART_A_PRE_VEC),
        (mask_p1, _HK_PART_A_P1_VEC),
        (mask_p2, _HK_PART_A_P2_VEC),
    ):
        if mask.any():
            pos = np.flatnonzero(mask)
            sf, ss = _lookup_table_vec(prices_r[pos], compiled)
            out_f[pos] = sf
            for p, text in zip(pos.tolist(), ss, strict=True):
                out_s[p] = text
    return out_f, out_s


def _cn_tick(record: dict) -> str:
    return "0.001" if record["assetClass"] == "fund" else "0.01"


_CN_20PCT_ETF_START = "2020-08-24"
_SZ_20PCT_ETFS = frozenset({
    "159915", "159948", "159952", "159957", "159958", "159964", "159967", "159977",
    "159781", "159782", "159783", "159784", "159785", "159786", "159787", "159788", "159789",
    "159810", "159820", "159853", "159887", "159500", "159509",
})
_CN_20PCT_ETF_NAME_TOKENS = ("科创", "创业板", "双创", "创50", "创成长", "创蓝筹", "star 50", "star50", "chinext")


def _is_cn_20pct_etf(number: str, exchange: str, name: str | None) -> bool:
    """True for STAR / ChiNext / Dual-Innovation ETFs eligible for 20% daily limits from 2020-08-24."""
    if exchange == "SH" and number.startswith(("588", "589")):
        return True
    if exchange == "SZ" and number in _SZ_20PCT_ETFS:
        return True
    if name:
        lowered = name.lower()
        return any(token in lowered for token in _CN_20PCT_ETF_NAME_TOKENS)
    return False


def cn_limit_pct(
    code: str,
    asset_class: str,
    day: str,
    is_st: bool | None,
    *,
    listed_date: str | None = None,
    trading_days_since_listing: int | None = None,
    name: str | None = None,
) -> tuple[Decimal | None, str]:
    """Return ``(limit_ratio, evidence)`` for an A-share session, or ``(None, reason)`` if unlimited or ST missing."""
    upper_code = code.strip().upper()
    number, _, exchange = upper_code.partition(".")
    if asset_class == "fund":
        if _is_cn_20pct_etf(number, exchange, name):
            if day >= _CN_20PCT_ETF_START:
                return Decimal("0.20"), "A-share STAR/ChiNext ETF 20% daily price limit (effective 2020-08-24)"
            return Decimal("0.10"), "A-share ETF/fund 10% daily price limit (pre-2020-08-24)"
        return Decimal("0.10"), "A-share ETF/fund 10% daily price limit"
    if exchange == "BJ":
        if listed_date is not None and day == listed_date:
            return None, "BSE IPO first trading day has no daily price limit"
        if trading_days_since_listing is not None and trading_days_since_listing == 0:
            return None, "BSE IPO first trading day has no daily price limit"
        return Decimal("0.30"), "BSE 30% daily price limit from second trading day"
    if exchange == "SH" and number.startswith(("688", "689")):
        if trading_days_since_listing is not None and trading_days_since_listing < 5:
            return None, "STAR Market first 5 trading days have no daily price limit"
        return Decimal("0.20"), "STAR Market 20% daily price limit"
    if exchange == "SZ" and number.startswith(("300", "301")):
        if day >= "2020-08-24":
            if trading_days_since_listing is not None and trading_days_since_listing < 5:
                return None, "ChiNext first 5 trading days have no daily price limit"
            return Decimal("0.20"), "ChiNext 20% daily price limit (effective 2020-08-24)"
        if is_st is None:
            return None, "ChiNext pre-2020-08-24 daily limit requires ST status for this date"
        return (Decimal("0.05"), "ChiNext ST 5% daily price limit (pre-2020-08-24)") if is_st else (
            Decimal("0.10"), "ChiNext 10% daily price limit (pre-2020-08-24)"
        )
    # Shanghai / Shenzhen Main Board (60*, 00*, 002*):
    if trading_days_since_listing is not None:
        if day >= "2023-04-10" and trading_days_since_listing < 5:
            return None, "Main board registration-system IPO first 5 trading days have no daily price limit"
        if trading_days_since_listing == 0:
            return None, "Main board IPO first trading day has no standard 10% price limit"
    if is_st is None:
        return None, "A-share mainboard daily limits require ST status, which is not available for this date"
    if is_st:
        if day >= "2026-07-06":
            return Decimal("0.10"), "Main board ST 10% daily price limit (effective 2026-07-06)"
        return Decimal("0.05"), "Main board ST 5% daily price limit"
    return Decimal("0.10"), "Main board 10% daily price limit"


def cn_price_limits(
    code: str,
    asset_class: str,
    day: str,
    reference: Decimal | None,
    increment: Decimal,
    is_st: bool | None,
    *,
    listed_date: str | None = None,
    trading_days_since_listing: int | None = None,
    raw_high: Decimal | None = None,
    raw_low: Decimal | None = None,
    name: str | None = None,
) -> tuple[Decimal | None, Decimal | None, str]:
    """Compute ``(rawLower, rawUpper, evidence)`` using ``ROUND_HALF_UP`` to ``increment``."""
    if reference is None:
        return None, None, "No previous close reference for daily price limit"
    pct, evidence = cn_limit_pct(
        code, asset_class, day, is_st,
        listed_date=listed_date, trading_days_since_listing=trading_days_since_listing, name=name,
    )
    if pct is None:
        return None, None, evidence
    raw_upper = (reference * (Decimal("1") + pct)).quantize(increment, rounding=ROUND_HALF_UP)
    raw_lower = (reference * (Decimal("1") - pct)).quantize(increment, rounding=ROUND_HALF_UP)
    if (raw_high is not None and raw_high > raw_upper) or (raw_low is not None and raw_low < raw_lower):
        return None, None, "Traded range exceeded standard daily percentage limit (no-limit session)"
    return raw_lower, raw_upper, evidence


_CN_20PCT_ETF_DT = np.datetime64(_CN_20PCT_ETF_START, "D")
_CN_CHINEXT_20PCT_DT = np.datetime64("2020-08-24", "D")
_CN_MAIN_REG_IPO_DT = np.datetime64("2023-04-10", "D")
_CN_ST_10PCT_DT = np.datetime64("2026-07-06", "D")

_CN_EVIDENCE: tuple[str, ...] = (
    "No previous close reference for daily price limit",                                       # 0
    "A-share STAR/ChiNext ETF 20% daily price limit (effective 2020-08-24)",                   # 1
    "A-share ETF/fund 10% daily price limit (pre-2020-08-24)",                                 # 2
    "A-share ETF/fund 10% daily price limit",                                                  # 3
    "BSE IPO first trading day has no daily price limit",                                      # 4
    "BSE 30% daily price limit from second trading day",                                       # 5
    "STAR Market first 5 trading days have no daily price limit",                              # 6
    "STAR Market 20% daily price limit",                                                       # 7
    "ChiNext first 5 trading days have no daily price limit",                                  # 8
    "ChiNext 20% daily price limit (effective 2020-08-24)",                                    # 9
    "ChiNext pre-2020-08-24 daily limit requires ST status for this date",                     # 10
    "ChiNext ST 5% daily price limit (pre-2020-08-24)",                                        # 11
    "ChiNext 10% daily price limit (pre-2020-08-24)",                                          # 12
    "Main board registration-system IPO first 5 trading days have no daily price limit",       # 13
    "Main board IPO first trading day has no standard 10% price limit",                        # 14
    "A-share mainboard daily limits require ST status, which is not available for this date",  # 15
    "Main board ST 10% daily price limit (effective 2026-07-06)",                              # 16
    "Main board ST 5% daily price limit",                                                      # 17
    "Main board 10% daily price limit",                                                        # 18
    "Traded range exceeded standard daily percentage limit (no-limit session)",                # 19
)


@lru_cache(maxsize=1)
def _ticks2_table() -> tuple[str, ...]:
    return tuple(f"{i // 100}.{i % 100:02d}" for i in range(20000))


@lru_cache(maxsize=1)
def _ticks3_table() -> tuple[str, ...]:
    return tuple(f"{i // 1000}.{i % 1000:03d}" for i in range(10000))


@lru_cache(maxsize=1)
def _ticks2_strip_table() -> tuple[str, ...]:
    return tuple((f"{i // 100}.{i % 100:02d}".rstrip("0").rstrip(".") or "0") for i in range(50000))


def _ns_to_local_date(ns: int, zone: ZoneInfo) -> str:
    """Convert epoch nanoseconds to local ISO date safely across Windows pre-1970 timestamps."""
    return (datetime(1970, 1, 1, tzinfo=UTC) + timedelta(microseconds=ns // 1000)).astimezone(zone).date().isoformat()


def _format_ticks(ticks: np.ndarray, scale_int: int) -> list[str | None]:
    if len(ticks) == 0:
        return []
    vals = ticks.tolist()
    if scale_int == 100:
        tbl = _ticks2_table()
        lim = len(tbl)
        return [None if v < 0 else (tbl[v] if v < lim else f"{v // 100}.{v % 100:02d}") for v in vals]
    tbl = _ticks3_table()
    lim = len(tbl)
    return [None if v < 0 else (tbl[v] if v < lim else f"{v // 1000}.{v % 1000:03d}") for v in vals]


def _format_ticks_triple(
    ref_ticks: np.ndarray,
    lo_ticks: np.ndarray,
    hi_ticks: np.ndarray,
    scale_int: int,
) -> tuple[list[str | None], list[str | None], list[str | None]]:
    if len(ref_ticks) == 0:
        return [], [], []
    return (
        _format_ticks(ref_ticks, scale_int),
        _format_ticks(lo_ticks, scale_int),
        _format_ticks(hi_ticks, scale_int),
    )


def _lookup_st_array(st_map: dict[str, bool] | None, day_strs: list[str], n: int) -> np.ndarray | None:
    """Return int8 array (-1 missing, 0 False, 1 True), or None if every day is known non-ST (False)."""
    if not st_map:
        return np.full(n, -1, dtype=np.int8)
    vals = list(map(st_map.get, day_strs))
    if None not in vals and True not in vals:
        return None
    return np.asarray([-1 if v is None else (1 if v else 0) for v in vals], dtype=np.int8)


def cn_price_limits_vec(
    code: str,
    asset_class: str,
    days: np.ndarray,
    day_strs: list[str],
    raw_close: np.ndarray,
    raw_high: np.ndarray,
    raw_low: np.ndarray,
    steps: np.ndarray,
    increment_str: str,
    st_map: dict[str, bool] | None = None,
    *,
    listed_date: str | None = None,
    days_since_listing: np.ndarray | None = None,
    name: str | None = None,
) -> tuple[list[str | None], list[str | None], list[str | None], np.ndarray, np.ndarray, np.ndarray, np.ndarray, list[str]]:
    """Vectorized A-share daily price limits using exact integer ``ROUND_HALF_UP`` arithmetic.

    Returns ``(rawReference, rawLower, rawUpper, ref_ticks, lower_ticks, upper_ticks, ev_codes, evidences)``.
    """
    n = len(days)
    if n == 0:
        empty_i = np.empty(0, dtype=np.int64)
        return [], [], [], empty_i, empty_i, empty_i, np.empty(0, dtype=np.int8), []
    days_d = days if isinstance(days, np.ndarray) and days.dtype == np.dtype("datetime64[D]") else np.asarray(days, dtype="datetime64[D]")
    scale_int = 1000 if increment_str == "0.001" else 100
    div_1e9 = 1_000_000 if scale_int == 1000 else 10_000_000

    ref_ticks = np.full(n, -1, dtype=np.int64)
    has_ref = np.zeros(n, dtype=bool)
    if n > 1:
        ref_scaled = np.round(raw_close[:-1] * steps[1:], 9)
        finite = np.isfinite(ref_scaled) & (ref_scaled >= 0.0)
        ref_1e9 = np.rint(np.where(finite, ref_scaled, 0.0) * 1_000_000_000.0).astype(np.int64)
        ref_ticks[1:] = np.where(finite, (ref_1e9 + (div_1e9 // 2)) // div_1e9, -1)
        has_ref[1:] = finite

    upper_code = code.strip().upper()
    number, _, exchange = upper_code.partition(".")
    pct = np.zeros(n, dtype=np.int64)
    ev = np.zeros(n, dtype=np.int8)

    if asset_class == "fund":
        if _is_cn_20pct_etf(number, exchange, name):
            post = days_d >= _CN_20PCT_ETF_DT
            pct = np.where(post, 20, 10)
            ev = np.where(post, 1, 2).astype(np.int8)
        else:
            pct.fill(10)
            ev.fill(3)
    elif exchange == "BJ":
        no_lim = np.zeros(n, dtype=bool)
        if listed_date is not None:
            no_lim |= days_d == np.datetime64(listed_date, "D")
        if days_since_listing is not None:
            no_lim |= days_since_listing == 0
        pct = np.where(no_lim, 0, 30)
        ev = np.where(no_lim, 4, 5).astype(np.int8)
    elif exchange == "SH" and number.startswith(("688", "689")):
        no_lim = (days_since_listing < 5) if days_since_listing is not None else np.zeros(n, dtype=bool)
        pct = np.where(no_lim, 0, 20)
        ev = np.where(no_lim, 6, 7).astype(np.int8)
    elif exchange == "SZ" and number.startswith(("300", "301")):
        post = days_d >= _CN_CHINEXT_20PCT_DT
        if post.any():
            ipo5 = post & (days_since_listing < 5) if days_since_listing is not None else np.zeros(n, dtype=bool)
            pct = np.where(post & ~ipo5, 20, pct)
            ev = np.where(ipo5, 8, np.where(post, 9, ev)).astype(np.int8)
        pre = ~post
        if pre.any():
            st_arr = _lookup_st_array(st_map, day_strs, n)
            if st_arr is None:
                pct = np.where(pre, 10, pct)
                ev = np.where(pre, 12, ev).astype(np.int8)
            else:
                pre_st_none = pre & (st_arr == -1)
                pre_st_true = pre & (st_arr == 1)
                pre_st_false = pre & (st_arr == 0)
                pct = np.where(pre_st_true, 5, np.where(pre_st_false, 10, pct))
                ev = np.where(pre_st_none, 10, np.where(pre_st_true, 11, np.where(pre_st_false, 12, ev))).astype(np.int8)
    else:
        # Shanghai / Shenzhen Main Board
        ipo5 = (
            (days_d >= _CN_MAIN_REG_IPO_DT) & (days_since_listing < 5)
            if days_since_listing is not None
            else np.zeros(n, dtype=bool)
        )
        ipo1 = (
            (~ipo5) & (days_since_listing == 0)
            if days_since_listing is not None
            else np.zeros(n, dtype=bool)
        )
        rem = (~ipo5) & (~ipo1)
        st_arr = _lookup_st_array(st_map, day_strs, n)
        if st_arr is None:
            pct = np.where(rem, 10, 0)
            ev = np.where(ipo5, 13, np.where(ipo1, 14, 18)).astype(np.int8)
        else:
            st_none = rem & (st_arr == -1)
            st_true = rem & (st_arr == 1)
            st_false = rem & (st_arr == 0)
            st_10 = st_true & (days_d >= _CN_ST_10PCT_DT)
            st_5 = st_true & (~st_10)
            pct = np.where(st_10 | st_false, 10, np.where(st_5, 5, 0))
            ev = np.where(
                ipo5, 13,
                np.where(
                    ipo1, 14,
                    np.where(
                        st_none, 15,
                        np.where(st_10, 16, np.where(st_5, 17, 18)),
                    ),
                ),
            ).astype(np.int8)

    # Session 0 (or any row with no previous close reference) always has no limit.
    ev = np.where(has_ref, ev, 0).astype(np.int8)
    valid = has_ref & (pct > 0)
    upper_ticks = np.where(valid, (ref_ticks * (100 + pct) + 50) // 100, -1)
    lower_ticks = np.where(valid, (ref_ticks * (100 - pct) + 50) // 100, -1)
    if valid.any():
        hi_r = np.round(raw_high, 9)
        lo_r = np.round(raw_low, 9)
        hi_ok = np.isfinite(hi_r)
        lo_ok = np.isfinite(lo_r)
        high_1e9 = np.rint(np.where(hi_ok, hi_r, 0.0) * 1_000_000_000.0).astype(np.int64)
        low_1e9 = np.rint(np.where(lo_ok, lo_r, 0.0) * 1_000_000_000.0).astype(np.int64)
        exceeded = valid & ((hi_ok & (high_1e9 > upper_ticks * div_1e9)) | (lo_ok & (low_1e9 < lower_ticks * div_1e9)))
        if exceeded.any():
            ev = np.where(exceeded, 19, ev).astype(np.int8)
            upper_ticks = np.where(exceeded, -1, upper_ticks)
            lower_ticks = np.where(exceeded, -1, lower_ticks)

    raw_ref_s, raw_lo_s, raw_hi_s = _format_ticks_triple(ref_ticks, lower_ticks, upper_ticks, scale_int)
    ev_table = _CN_EVIDENCE
    evidences = [ev_table[c] for c in ev.tolist()]
    return raw_ref_s, raw_lo_s, raw_hi_s, ref_ticks, lower_ticks, upper_ticks, ev, evidences


_TW_EVIDENCE: tuple[str, ...] = (
    "No previous close reference for daily price limit",                                       # 0
    "Taiwan IPO first 5 trading days have no daily price limit",                               # 1
    "Taiwan 7% daily price limit (pre-2015-06-01)",                                            # 2
    "Taiwan 10% daily price limit (effective 2015-06-01)",                                     # 3
    "Traded range exceeded standard daily percentage limit (no-limit session)",                # 4
)


def _tw_tick_cents_vec(p_1e4: np.ndarray, is_new: np.ndarray) -> np.ndarray:
    """Taiwan stock tick step in cents (0.01 TWD) for prices expressed in 1e-4 TWD units."""
    return np.where(
        p_1e4 < 100_000,
        1,
        np.where(
            p_1e4 < 500_000,
            5,
            np.where(
                p_1e4 < 1_000_000,
                10,
                np.where(
                    p_1e4 < 5_000_000,
                    50,
                    np.where(is_new | (p_1e4 < 10_000_000), 100, 500),
                ),
            ),
        ),
    ).astype(np.int64)


def _tw_align_tick_cents_vec(ref_1e9: np.ndarray, is_new: np.ndarray) -> np.ndarray:
    """Align theoretical TW ex-dividend/ex-right reference prices (1e-9 TWD) to nearest valid tick (half-up).

    Implements TWSE Operating Rules Art. 58-3 / 63 / 67 opening auction reference price (開盤競價基準):
    rounds to the nearest valid tick increment (half-up on exact midpoint) before computing daily limits.
    """
    t_cents = np.where(
        ref_1e9 < 10_000_000_000,
        1,
        np.where(
            ref_1e9 < 50_000_000_000,
            5,
            np.where(
                ref_1e9 < 100_000_000_000,
                10,
                np.where(
                    ref_1e9 < 500_000_000_000,
                    50,
                    np.where(is_new | (ref_1e9 < 1_000_000_000_000), 100, 500),
                ),
            ),
        ),
    ).astype(np.int64)
    t_1e9 = t_cents * 10_000_000
    lo_cents = (ref_1e9 // t_1e9) * t_cents
    hi_cents = lo_cents + t_cents
    # Defensive band-boundary check if rounding down ever crosses below a tick-band threshold.
    lo_t_cents = _tw_tick_cents_vec(lo_cents * 100, is_new)
    crossed = lo_t_cents < t_cents
    if crossed.any():
        lo_t_1e9 = lo_t_cents * 10_000_000
        lo_cents = np.where(crossed, (ref_1e9 // lo_t_1e9) * lo_t_cents, lo_cents)
    lo_1e9 = lo_cents * 10_000_000
    hi_1e9 = hi_cents * 10_000_000
    aligned = np.where((ref_1e9 - lo_1e9) >= (hi_1e9 - ref_1e9), hi_cents, lo_cents)
    return np.maximum(aligned, 1)


def tw_price_limits_vec(
    days: np.ndarray,
    raw_close: np.ndarray,
    raw_high: np.ndarray,
    raw_low: np.ndarray,
    steps: np.ndarray,
    *,
    days_since_listing: np.ndarray | None = None,
) -> tuple[list[str | None], list[str | None], list[str | None], np.ndarray, np.ndarray, np.ndarray, np.ndarray, list[str]]:
    """Vectorized Taiwan equity daily price limits using exact integer-cent (1e-4 TWD) arithmetic.

    Implements TWSE/TPEx Operating Rules Art. 58-3, 62, 63 & 67:
    - +-7% prior to 2015-06-01, +-10% from 2015-06-01; first 5 IPO trading days unlimited.
    - Ex-dividend / ex-right days align the theoretical reference price to the nearest valid tick
      (開盤競價基準, half-up) before computing +-pct limits.
    - Cross-band inward rounding: upper floors to tick at upper band, lower ceils to tick at lower band.
    - Minimum 1-tick rule: upper > ref and lower < ref (clamped >= 0.01).
    - Safety valve: any session where raw high > upper or raw low < lower becomes unlimited.
    """
    n = len(days)
    if n == 0:
        empty_i = np.empty(0, dtype=np.int64)
        return [], [], [], empty_i, empty_i, empty_i, np.empty(0, dtype=np.int8), []
    days_d = days if isinstance(days, np.ndarray) and days.dtype == np.dtype("datetime64[D]") else np.asarray(days, dtype="datetime64[D]")
    scale_int = 100
    div_1e9 = 10_000_000
    is_new = days_d >= _TW_STOCK_NEW_DT

    ref_cents = np.full(n, -1, dtype=np.int64)
    has_ref = np.zeros(n, dtype=bool)
    if n > 1:
        ref_scaled = np.round(raw_close[:-1] * steps[1:], 9)
        finite = np.isfinite(ref_scaled) & (ref_scaled > 0.0)
        ref_1e9 = np.rint(np.where(finite, ref_scaled, 0.0) * 1_000_000_000.0).astype(np.int64)
        computed_ref = np.where(finite, (ref_1e9 + (div_1e9 // 2)) // div_1e9, -1)
        ex_mask = finite & (steps[1:] != 1.0)
        if ex_mask.any():
            aligned_ex = _tw_align_tick_cents_vec(ref_1e9, is_new[1:])
            computed_ref = np.where(ex_mask, aligned_ex, computed_ref)
        ref_cents[1:] = np.where(computed_ref > 0, computed_ref, -1)
        has_ref[1:] = ref_cents[1:] > 0

    ipo5 = (days_since_listing < 5) if days_since_listing is not None else np.zeros(n, dtype=bool)
    post_10 = days_d >= _TW_10PCT_DT
    pct = np.where(ipo5, 0, np.where(post_10, 10, 7)).astype(np.int64)
    ev = np.where(ipo5, 1, np.where(post_10, 3, 2)).astype(np.int8)
    ev = np.where(has_ref, ev, 0).astype(np.int8)
    valid = has_ref & (pct > 0)

    safe_ref = np.where(valid, ref_cents, 0)
    u_num = safe_ref * (100 + pct)
    t_u = _tw_tick_cents_vec(u_num, is_new)
    upper = (u_num // (100 * t_u)) * t_u
    t_ref_up = _tw_tick_cents_vec(safe_ref * 100, is_new)
    upper = np.where(upper <= safe_ref, safe_ref + t_ref_up, upper)

    l_num = safe_ref * (100 - pct)
    t_l = _tw_tick_cents_vec(l_num, is_new)
    lower = ((l_num + 100 * t_l - 1) // (100 * t_l)) * t_l
    t_ref_dn = _tw_tick_cents_vec(np.maximum(safe_ref * 100 - 1, 0), is_new)
    lower = np.where(lower >= safe_ref, np.maximum(1, safe_ref - t_ref_dn), lower)

    upper_cents = np.where(valid, upper, -1)
    lower_cents = np.where(valid, lower, -1)

    if valid.any():
        hi_r = np.round(raw_high, 9)
        lo_r = np.round(raw_low, 9)
        hi_ok = np.isfinite(hi_r)
        lo_ok = np.isfinite(lo_r)
        high_1e9 = np.rint(np.where(hi_ok, hi_r, 0.0) * 1_000_000_000.0).astype(np.int64)
        low_1e9 = np.rint(np.where(lo_ok, lo_r, 0.0) * 1_000_000_000.0).astype(np.int64)
        exceeded = valid & ((hi_ok & (high_1e9 > upper_cents * div_1e9)) | (lo_ok & (low_1e9 < lower_cents * div_1e9)))
        if exceeded.any():
            ev = np.where(exceeded, 4, ev).astype(np.int8)
            upper_cents = np.where(exceeded, -1, upper_cents)
            lower_cents = np.where(exceeded, -1, lower_cents)

    raw_ref_s, raw_lo_s, raw_hi_s = _format_ticks_triple(ref_cents, lower_cents, upper_cents, scale_int)
    ev_table = _TW_EVIDENCE
    evidences = [ev_table[c] for c in ev.tolist()]
    return raw_ref_s, raw_lo_s, raw_hi_s, ref_cents, lower_cents, upper_cents, ev, evidences


def tw_price_limits(
    day: str,
    reference: Decimal | None,
    *,
    trading_days_since_listing: int | None = None,
    raw_high: Decimal | None = None,
    raw_low: Decimal | None = None,
) -> tuple[Decimal | None, Decimal | None, str]:
    """Scalar convenience wrapper over ``tw_price_limits_vec`` for a single Taiwan equity session."""
    if reference is None or reference <= 0:
        return None, None, _TW_EVIDENCE[0]
    days = np.asarray([np.datetime64(day, "D"), np.datetime64(day, "D")], dtype="datetime64[D]")
    rc = np.asarray([float(reference), float(reference)], dtype=np.float64)
    rh = np.asarray([np.nan, float(raw_high) if raw_high is not None else np.nan], dtype=np.float64)
    rl = np.asarray([np.nan, float(raw_low) if raw_low is not None else np.nan], dtype=np.float64)
    steps = np.ones(2, dtype=np.float64)
    dsl = (
        np.asarray([trading_days_since_listing, trading_days_since_listing], dtype=np.int64)
        if trading_days_since_listing is not None
        else None
    )
    _ref, lo_s, hi_s, _rt, _lt, _ht, _ec, evs = tw_price_limits_vec(days, rc, rh, rl, steps, days_since_listing=dsl)
    return (
        Decimal(lo_s[1]) if lo_s[1] is not None else None,
        Decimal(hi_s[1]) if hi_s[1] is not None else None,
        evs[1],
    )


def static_terms(record: dict) -> dict:
    """Dated execution rules of a US or A-share (Shanghai, Shenzhen, Beijing) listing."""
    market, code = record["venueId"], record["symbol"]
    china = market == "CN" and code.endswith((".SH", ".SZ", ".BJ"))
    us = market == "US"
    if not china and not us:
        raise MarketError("unsupported", t("Market has no verified stock trading rules for {code}", code=code))
    currency = record.get("currency") or ("CNY" if china else "USD")
    star = china and code.startswith(("688", "689"))
    bse = china and code.endswith(".BJ")
    return {
        "version": VERSION, "currency": currency,
        "timezone": calendars.timezone(record["calendarId"]),
        "dayStart": calendars.day_start(record["calendarId"]) or "00:00",
        "tickSchedule": tick_schedule("CN", fixed_increment=_cn_tick(record)) if china else tick_schedule("US"),
        "orderSize": {"minimum": 200 if star else 100 if china else 1, "increment": 1 if star or bse or us else 100,
                      "oddLotSellOnly": china, "oddLotSellAll": china,
                      "effectiveFrom": "2021-11-15" if bse else "2019-07-22" if star else "1990-01-01",
                      "evidence": RULES if china else COMMISSION},
        "settlement": {"sellAfterTradingDays": 1 if china else 0, "calendarId": record["calendarId"],
                       "evidence": RULES if china else
                       "US cash-share resale assumption; broker settlement restrictions excluded"},
        "commission": {"rate": "0.0003" if china else "0", "perShare": "0" if china else "0.005",
                       "minimum": "5" if china else "1", "maximumRate": None if china else "0.01",
                       "assumption": "Research commission assumption; override in account settings",
                       "evidence": "TALYX research assumption" if china else COMMISSION},
        "taxes": ([{"effectiveFrom": "2008-09-19", "effectiveUntil": "2023-08-27", "buyRate": "0", "sellRate": "0.001",
                    "roundUpTo": None, "taxCurrency": record["currency"], "evidence": TAX},
                   {"effectiveFrom": "2023-08-28", "effectiveUntil": None, "buyRate": "0", "sellRate": "0.0005",
                    "roundUpTo": None, "taxCurrency": record["currency"], "evidence": TAX}] if china and record["assetClass"] != "fund" else []),
        "limitations": ["Free source histories may omit delisted constituents (survivorship bias)."]
        + ([] if china else ["US default commission excludes separately billed regulatory/venue fees; "
                             "broker-specific fees require an account override."]),
        "sessions": [],
    }


def tw_terms(record: dict) -> dict:
    """Dated execution rules for a Taiwan (TWSE / TPEx) equity or fund listing."""
    currency = str(record.get("currency") or "TWD").strip().upper() or "TWD"
    spread_table = resolve_tw_spread_table(record)
    sec_type = str(record.get("securityType") or "").strip().lower()
    is_tdr = sec_type == "depositary_receipt"
    if not sec_type and record.get("symbol"):
        classified = classify_tw_security(str(record["symbol"]), record.get("name"))
        if classified is not None and classified[1] == "depositary_receipt":
            is_tdr = True
    sell_tax = "0.001" if (record.get("assetClass") == "fund" or is_tdr) else "0.003"
    min_commission = {"TWD": "20", "USD": "1", "CNY": "5"}.get(currency, "0")
    return {
        "version": VERSION,
        "currency": currency,
        "timezone": calendars.timezone(record["calendarId"]),
        "dayStart": calendars.day_start(record["calendarId"]) or "00:00",
        "spreadTable": spread_table,
        "tickSchedule": tick_schedule("TW", spread_table),
        "orderSize": {
            "minimum": 1000,
            "increment": 1000,
            "oddLotSellOnly": True,
            "oddLotSellAll": True,
            "effectiveFrom": "2005-03-01",
            "evidence": TW_RULES,
        },
        "settlement": {
            "sellAfterTradingDays": 0,
            "calendarId": record["calendarId"],
            "evidence": TW_RULES,
        },
        "commission": {
            "rate": "0.001425",
            "perShare": "0",
            "minimum": min_commission,
            "maximumRate": None,
            "assumption": "Statutory maximum Taiwan brokerage commission (0.1425%); electronic discounts require an account override",
            "evidence": TW_RULES,
        },
        "taxes": [
            {
                "effectiveFrom": "1993-02-01",
                "effectiveUntil": None,
                "buyRate": "0",
                "sellRate": sell_tax,
                "roundUpTo": None,
                "taxCurrency": currency,
                "evidence": TW_TAX,
            }
        ],
        "limitations": [
            "Intraday day-trading 0.15% STT reduction is not applied automatically; override in account settings if applicable.",
            "Bond ETF 0% STT exemption (through 2036-12-31) is not detected automatically; bond ETFs default to 0.1% ETF STT.",
            "Broker electronic-order commission discounts are excluded; statutory 0.1425% ceiling is used by default.",
            "Intraday odd-lot separate order-book matching is excluded; only residual odd-lot full-close sells are modeled.",
            "Free Yahoo histories may omit delisted constituents (survivorship bias) and cash capital-increase adjustments.",
        ],
        "sessions": [],
    }


def hk_terms(record, board, observed):
    fees = "https://www.hkex.com.hk/Services/Rules-and-Forms-and-Fees/Fees/Securities-(Hong-Kong)/Trading/Transaction"
    spread_table = resolve_hk_spread_table(record, board)
    return {
        "version": VERSION, "currency": record["currency"],
        "timezone": calendars.timezone(record["calendarId"]),
        "dayStart": calendars.day_start(record["calendarId"]) or "00:00",
        "spreadTable": spread_table,
        "tickSchedule": tick_schedule("HK", spread_table),
        "orderSize": {"minimum": board["size"], "increment": board["size"], "oddLotSellOnly": True,
                      "oddLotSellAll": True, "effectiveFrom": observed, "evidence": HKEX_LIST},
        "settlement": {"sellAfterTradingDays": 0, "calendarId": record["calendarId"],
                       "evidence": "https://www.hkex.com.hk/Services/Settlement-and-Depository/Settlement"},
        "commission": {"rate": "0.0008", "perShare": "0", "minimum": {"HKD": "18", "CNY": "15",
                                                                         "USD": "2.25"}[record["currency"]],
                       "maximumRate": None, "assumption": t("Hong Kong stock commission assumption"),
                       "evidence": COMMISSION},
        "taxes": [{"effectiveFrom": start, "effectiveUntil": end, "buyRate": rate, "sellRate": rate,
                   "roundUpTo": "1", "taxCurrency": "HKD", "evidence": fees} for start, end, rate in (
                       ("2001-09-01", "2021-07-31", "0.001"), ("2021-08-01", "2023-11-16", "0.0013"),
                       ("2023-11-17", None, "0.001"))] if board["stampDuty"] else [],
        "limitations": [], "sessions": [],
    }


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                                     allow_nan=False).encode()).hexdigest()


def _text(value: float) -> str:
    return np.format_float_positional(float(value), trim="-")


def _price(value: float) -> str:
    """A stored price as written by the source (float64 noise below 1e-9 dropped)."""
    return _text(round(float(value), 9))


def _format_floats(arr: np.ndarray) -> list[str]:
    """Vectorized float64 -> shortest positional decimal strings without scientific notation."""
    a = np.ascontiguousarray(arr, dtype=np.float64)
    if len(a) == 0:
        return []
    raw = orjson.dumps(a, option=orjson.OPT_SERIALIZE_NUMPY)
    if b"-0.0" in raw:
        raw = raw.replace(b"-0.0,", b"0,").replace(b"-0.0]", b"0]")
    if b".0," in raw:
        raw = raw.replace(b".0,", b",")
    if raw.endswith(b".0]"):
        raw = raw[:-3] + b"]"
    out = raw[1:-1].decode("ascii").split(",")
    if b"e" in raw:
        vals = a.tolist()
        for i, text in enumerate(out):
            if "e" in text:
                val = vals[i]
                if val == 0.0:
                    out[i] = "0"
                elif abs(val) < 1.0:
                    out[i] = f"{val:.15f}".rstrip("0").rstrip(".") or "0"
                else:
                    out[i] = np.format_float_positional(val, trim="-")
    return out


def _format_prices_fast(arr: np.ndarray) -> list[str]:
    """Fast 2-decimal lookup table path for typical stock prices, falling back to ``_format_floats``."""
    if len(arr) == 0:
        return []
    if np.isfinite(arr).all():
        scaled = arr * 100.0
        as_int = np.rint(scaled).astype(np.int64)
        if np.all(np.abs(scaled - as_int) < 1e-9):
            lo = int(as_int.min())
            hi = int(as_int.max())
            tbl = _ticks2_strip_table()
            if lo >= 0 and hi < len(tbl):
                return [tbl[i] for i in as_int.tolist()]
    return _format_floats(arr)


def _format_volumes(arr: np.ndarray) -> list[str]:
    """Fast integer path for whole-share volumes (avoids float ``.0`` stripping), falling back to ``_format_floats``."""
    a = np.ascontiguousarray(arr, dtype=np.float64)
    if len(a) == 0:
        return []
    if np.isfinite(a).all():
        as_int = a.astype(np.int64)
        if np.array_equal(as_int, a):
            return orjson.dumps(as_int, option=orjson.OPT_SERIALIZE_NUMPY)[1:-1].decode("ascii").split(",")
    return _format_floats(a)


def _format_small_errors(err_f: np.ndarray) -> list[str]:
    """Vectorized formatting for non-negative price-map rounding errors without scientific notation."""
    n = len(err_f)
    if n == 0:
        return []
    r = np.where(err_f < 1e-15, 0.0, np.round(err_f, 12))
    if float(r.max()) >= 1.0:
        return ["0" if x == 0.0 else (f"{x:.12f}".rstrip("0").rstrip(".") or "0") for x in r.tolist()]
    if float(r.max()) == 0.0:
        return ["0"] * n
    # Adding 1.0 keeps every value in [1.0, 2.0), so orjson emits zero scientific notation.
    raw = orjson.dumps(np.ascontiguousarray(r + 1.0, dtype=np.float64), option=orjson.OPT_SERIALIZE_NUMPY)
    if raw == b"[1.0]":
        return ["0"]
    if b"1.0" in raw:
        raw = (
            raw.replace(b"[1.0,", b"[0,")
            .replace(b",1.0,", b",0,")
            .replace(b",1.0,", b",0,")
            .replace(b",1.0]", b",0]")
        )
    raw = raw.replace(b"[1.", b"[0.").replace(b",1.", b",0.")
    return raw[1:-1].decode("ascii").split(",")


def _format_piecewise_floats(arr: np.ndarray) -> list[str]:
    """Fast exact positional formatting for piecewise-constant arrays (e.g. price multipliers)."""
    n = len(arr)
    if n == 0:
        return []
    changes = np.flatnonzero(arr[1:] != arr[:-1]) + 1
    if len(changes) == 0:
        val = float(arr[0])
        return ["1" if val == 1.0 else _text(val)] * n
    starts = np.concatenate(([0], changes))
    ends = np.concatenate((changes, [n]))
    out: list[str] = []
    for a, b in zip(starts.tolist(), ends.tolist(), strict=True):
        val = float(arr[a])
        out.extend(["1" if val == 1.0 else _text(val)] * (b - a))
    return out


def _format_scaled_increments(
    inc_s: list[str],
    inc_f: np.ndarray,
    pm: np.ndarray,
    pm_s: list[str],
    unadjusted: bool,
) -> list[str]:
    """Exact Decimal ``increment * scale`` computed once per piecewise-constant run."""
    n = len(inc_f)
    if n == 0 or unadjusted:
        return inc_s
    changes = np.flatnonzero((inc_f[1:] != inc_f[:-1]) | (pm[1:] != pm[:-1])) + 1
    if len(changes) == 0:
        if not inc_s[0] or not np.isfinite(inc_f[0]):
            return [""] * n
        return [str(Decimal(inc_s[0]) * Decimal(pm_s[0]))] * n
    starts = np.concatenate(([0], changes))
    ends = np.concatenate((changes, [n]))
    out: list[str] = []
    for a, b in zip(starts.tolist(), ends.tolist(), strict=True):
        if not inc_s[a] or not np.isfinite(inc_f[a]):
            text = ""
        else:
            text = inc_s[a] if pm[a] == 1.0 else str(Decimal(inc_s[a]) * Decimal(pm_s[a]))
        out.extend([text] * (b - a))
    return out


_GET_DICT = attrgetter("__dict__")


class _SessionSame:
    """Key-sharing dict builder for unadjusted non-CN sessions."""

    def __init__(self, d, op, cl, pm, o, h, lo, c, rv, rinc, ev):
        rohlc = [o, h, lo, c]
        self.sessionDate = d
        self.openAt = op
        self.closeAt = cl
        self.priceMap = pm
        self.rawOHLC = rohlc
        self.adjustedOHLC = rohlc
        self.sourceOHLC = rohlc
        self.rawRestorationFactor = "1"
        self.rawVolume = rv
        self.adjustedVolume = rv
        self.rawReference = None
        self.rawLower = None
        self.rawUpper = None
        self.lower = None
        self.upper = None
        self.rawPriceIncrement = rinc
        self.priceIncrement = rinc
        self.priceLimitEvidence = ev


class _SessionAdj:
    """Key-sharing dict builder for adjusted non-CN sessions."""

    def __init__(self, d, op, cl, pm, ro, rh, rl, rc, ao, ah, al, ac, rv, av, rinc, ainc, ev):
        rohlc = [ro, rh, rl, rc]
        self.sessionDate = d
        self.openAt = op
        self.closeAt = cl
        self.priceMap = pm
        self.rawOHLC = rohlc
        self.adjustedOHLC = [ao, ah, al, ac]
        self.sourceOHLC = rohlc
        self.rawRestorationFactor = "1"
        self.rawVolume = rv
        self.adjustedVolume = av
        self.rawReference = None
        self.rawLower = None
        self.rawUpper = None
        self.lower = None
        self.upper = None
        self.rawPriceIncrement = rinc
        self.priceIncrement = ainc
        self.priceLimitEvidence = ev


class _SessionLimitSame:
    """Key-sharing dict builder for unadjusted sessions with daily price limits (CN / TW equity)."""

    def __init__(self, d, op, cl, pm, o, h, lo, c, rv, rref, rlo, rhi, rinc, ev):
        rohlc = [o, h, lo, c]
        self.sessionDate = d
        self.openAt = op
        self.closeAt = cl
        self.priceMap = pm
        self.rawOHLC = rohlc
        self.adjustedOHLC = rohlc
        self.sourceOHLC = rohlc
        self.rawRestorationFactor = "1"
        self.rawVolume = rv
        self.adjustedVolume = rv
        self.rawReference = rref
        self.rawLower = rlo
        self.rawUpper = rhi
        self.lower = rlo
        self.upper = rhi
        self.rawPriceIncrement = rinc
        self.priceIncrement = rinc
        self.priceLimitEvidence = ev


class _SessionLimitAdj:
    """Key-sharing dict builder for adjusted sessions with daily price limits (CN / TW equity)."""

    def __init__(self, d, op, cl, pm, ro, rh, rl, rc, ao, ah, al, ac, rv, av, rref, rlo, rhi, alo, ahi, rinc, ainc, ev):
        rohlc = [ro, rh, rl, rc]
        self.sessionDate = d
        self.openAt = op
        self.closeAt = cl
        self.priceMap = pm
        self.rawOHLC = rohlc
        self.adjustedOHLC = [ao, ah, al, ac]
        self.sourceOHLC = rohlc
        self.rawRestorationFactor = "1"
        self.rawVolume = rv
        self.adjustedVolume = av
        self.rawReference = rref
        self.rawLower = rlo
        self.rawUpper = rhi
        self.lower = alo
        self.upper = ahi
        self.rawPriceIncrement = rinc
        self.priceIncrement = ainc
        self.priceLimitEvidence = ev


def _build_price_maps(scales: list[str], errors: list[str]) -> list[dict[str, str]]:
    """Deduplicate identical ``(scale, maxError)`` priceMap dicts within a series."""
    cache: dict[tuple[str, str], dict[str, str]] = {("1", "0"): _IDENTITY_PRICE_MAP}
    out: list[dict[str, str]] = []
    append = out.append
    get = cache.get
    for sc, er in zip(scales, errors):
        key = (sc, er)
        pm = get(key)
        if pm is None:
            pm = {"scale": sc, "offset": "0", "maxError": er}
            cache[key] = pm
        append(pm)
    return out


@lru_cache(maxsize=32)
def _schedule_cache(calendar_id: str):
    days, opens, closes, _, _ = calendars._schedule(calendar_id)
    mids = calendars._session_midnights(calendar_id)
    day_strs = [str(d) for d in days]
    open_strs = [str(int(x)) for x in opens]
    close_strs = [str(int(x)) for x in closes]
    zone = ZoneInfo(calendars.timezone(calendar_id))
    return days, mids, opens, closes, day_strs, open_strs, close_strs, zone


class Terms:
    def __init__(self, market):
        self.market = market
        self.board_lots = DocumentStore(market.root, "board-lots")

    async def read(self, value: dict) -> dict:
        records = [self.market.instrument_record(item) for item in value["instruments"]]
        windowed = any(name in value for name in ("series", "start", "end"))
        if windowed and not all(name in value for name in ("series", "start", "end")):
            raise MarketError("invalid_input", t("Stock sessions need series, start and end together"))
        start, end = (int(value["start"]), int(value["end"])) if windowed else (0, 0)
        if windowed and start >= end:
            raise MarketError("invalid_input", t("start must be before end"))
        selected = {}
        for item in value.get("series", []):
            series = MarketSeries.from_wire(item)
            selected[series.instrumentId] = series
        items = []
        for record, given in zip(records, value["instruments"], strict=True):
            item = await self._terms(record)
            if windowed and record["identityVersion"] == 2 and record["assetClass"] in ("equity", "fund") \
                    and "stock" in item:
                series = selected.get(record["instrumentId"]) or selected.get(given["instrumentId"])
                if series is None:
                    raise MarketError("invalid_input", t("No series given for {symbol}", symbol=record['symbol']))
                if series.instrumentId != record["instrumentId"]:
                    series = _rebase(series, record)
                item["stock"] = await self._sessions(record, series, item["stock"], start, end,
                                                     bool(value.get("allowMissingPrices")))
            if record["identityVersion"] == 2 and record["venueId"] in ("US", "HK", "TW") \
                    and record["assetClass"] in ("equity", "fund"):
                # After the sessions: their window may hold the first stored close.
                await self._price_increment(record, item)
            items.append(item)
        return {"items": items, "asOf": str(now_ns())}

    async def _terms(self, record: dict) -> dict:
        cal_id = record.get("calendarId") or calendars.CONTINUOUS
        try:
            tz = calendars.timezone(cal_id)
            day_start = calendars.day_start(cal_id) or "00:00"
        except MarketError:
            tz = "UTC"
            day_start = "00:00"
        item = {
            "instrumentId": record["instrumentId"],
            "timezone": tz,
            "dayStart": day_start,
            **{name: None for name in FIELDS},
            "unavailable": {},
        }
        if record["identityVersion"] == 2:
            if record["venueId"].lower().startswith("mt5:") or record.get("marketType") == "cfd":
                mt5_entry = self.market.registry.entries.get("mt5")
                cfd = await in_worker(mt5_entry.source.cfd_terms, record) if mt5_entry else None
                if cfd is None:
                    reason = f"No cached MetaTrader 5 specification for {record['symbol']}"
                    item["unavailable"].update({name: reason for name in (*FIELDS, "cfd")})
                    return item
                if cfd.get("timezone"):
                    item["timezone"] = cfd["timezone"]
                if cfd.get("dayStart") is not None:
                    item["dayStart"] = cfd["dayStart"]
                item.update(
                    cfd=cfd,
                    minQuantity=cfd["volumeMin"],
                    quantityIncrement=cfd["volumeStep"],
                    quantityUnit="lots",
                    contractMultiplier=cfd["contractSize"],
                    priceIncrement=cfd["tickSize"],
                )
                item["unavailable"]["fees"] = "CFD spread and swap terms are in cfd; maker/taker does not represent them"
                return item
            if record["assetClass"] not in ("equity", "fund"):
                reason = f"Market has no trading terms for {record['assetClass']} listings"
                if (
                    record["venueId"] == "FX"
                    and record["assetClass"] in ("precious_metal", "fx")
                    and not str(record["symbol"]).upper().endswith("=X")
                ):
                    fx_mat = precious_fx_terms(record["symbol"])
                    if fx_mat is not None:
                        item.update(
                            minQuantity=fx_mat["minQuantity"],
                            quantityIncrement=fx_mat["quantityIncrement"],
                            quantityUnit=fx_mat["quantityUnit"],
                            contractMultiplier=fx_mat["contractMultiplier"],
                            priceIncrement=fx_mat["priceIncrement"],
                            fx=fx_mat["fx"],
                        )
                        item["unavailable"]["fees"] = (
                            "Spot FX and precious-metal spread and margin assumptions are in fx; "
                            "maker/taker does not represent them"
                        )
                        return item
                item["unavailable"].update({name: reason for name in FIELDS})
                return item
            try:
                if record["venueId"] == "HK" and record["assetClass"] in ("equity", "fund"):
                    lots = await in_worker(self.board_lots.read, "HK")
                    if lots is None:  # the HKEX list was last read by a version that kept no board lots: read it now
                        await self.market.instruments.load("hkex", "HK", "listings")
                        lots = await in_worker(self.board_lots.read, "HK")
                    board = lots["listings"].get(record["symbol"]) if lots and record["active"] else None
                    if board is None:
                        raise MarketError("no_data", t("No HKEX board lot for {symbol}", symbol=record["symbol"]))
                    stock = hk_terms(record, board, lots["date"])
                elif record["venueId"] == "TW" and record["assetClass"] in ("equity", "fund"):
                    stock = tw_terms(record)
                else:
                    stock = static_terms(record)
            except MarketError as exc:
                item["unavailable"].update({name: exc.message for name in (*FIELDS, "stock")})
                return item
            item.update(stock=stock, minQuantity=str(stock["orderSize"]["minimum"]),
                        quantityIncrement=str(stock["orderSize"]["increment"]), quantityUnit="shares",
                        contractMultiplier="1", priceIncrement=_cn_tick(record) if record["venueId"] == "CN" else None)
            item["unavailable"]["fees"] = ("Stock commission, order minimum and directional taxes are in stock; "
                                           "maker/taker does not represent them")
            return item
        sources = [source_id for source_id, _row in self.market.registry.rank(record, "bars", history=False)
                   if hasattr(self.market.registry.entry(source_id).source, "terms")]
        if not sources:
            reason = f"No source gives trading terms for {record['venueId']} {record['marketType']} contracts"
            item["unavailable"].update({name: reason for name in FIELDS})
            return item
        target = self.market.data.target(record, "production", sources[0])
        found = await self.market.registry.call(sources[0], "terms", target)
        item.update({name: found.get(name) for name in FIELDS})
        item["unavailable"].update(found.get("unavailable") or {})
        return item

    def _hk_spread_table(self, record: dict, lots: dict | None = None) -> str:
        if lots is None:
            lots = self.board_lots.read("HK")
        board = (lots or {}).get("listings", {}).get(record["symbol"])
        return resolve_hk_spread_table(record, board)

    async def _price_increment(self, record: dict, item: dict) -> None:
        """US, Hong Kong and Taiwan steps depend on the price: the step at the latest stored daily close."""
        item["priceIncrement"] = None
        latest = await in_worker(self._latest_close, record)
        if latest is None:
            item["unavailable"]["priceIncrement"] = (f"{record['symbol']}'s step depends on its price and no daily "
                                                     "close is stored yet")
            return
        if record["venueId"] == "HK":
            spread_table = await in_worker(self._hk_spread_table, record)
        elif record["venueId"] == "TW":
            spread_table = resolve_tw_spread_table(record)
        else:
            spread_table = None
        try:
            item["priceIncrement"] = str(tick(record["venueId"], latest[0], latest[1], spread_table))
        except MarketError as exc:
            item["unavailable"]["priceIncrement"] = exc.message
            return
        item["unavailable"].pop("priceIncrement", None)

    def _latest_close(self, record: dict) -> tuple[float, str] | None:
        series = ohlcv_series(MarketInstrument.from_wire(record), "1d", adjustment="raw")
        key = self.market.data.plan(record, series, None, local_only=True).key
        pointer = self.market.store.pointer(key)
        if not pointer or pointer.get("last") is None:
            return None
        last = int(pointer["last"])
        rows = self.market.store.read(key, last, last + 1)
        day = calendars.trading_day(record["calendarId"], np.asarray([last], dtype=np.int64))[0]
        return float(rows["close"][-1]), str(day)

    # ── stock sessions ──────────────────────────────────────────────────────

    async def _sessions(self, record: dict, series: MarketSeries, stock: dict, start: int, end: int,
                        allow_missing: bool) -> dict:
        if series.capability != "ohlcv" or series.timeframe != "1d":
            raise MarketError("unsupported", t("Stock sessions are daily: give a 1d price series"))
        data = self.market.data
        instrument_id = record["instrumentId"]
        # Fill without constructing a wire page which this calculation would discard.
        plan = await in_worker(data.plan, record, series, start)
        filled = await data.fill(plan, start, end, limit=READ_REQUEST_LIMIT)
        await data.fill_actions(plan, start, end, READ_REQUEST_LIMIT, "production")
        raw_series = ohlcv_series(MarketInstrument.from_wire(record), "1d", session_scope=series.sessionScope,
                                  adjustment="raw")
        raw_plan = data.plan(record, raw_series, start, local_only=True)
        adjusted_plan = raw_plan if series.adjustment == "raw" else data.plan(record, series, start, local_only=True)
        revision = data.revision(adjusted_plan)
        raw = await in_worker(data.local_rows, raw_plan, start, end)
        if not raw or not bars.length(raw):
            problem = filled.problem or await in_worker(data.waiting_problem, plan, start, end)
            if problem:
                raise _problem_error(problem)
            raise MarketError("no_data", t("{symbol}: no closed sessions in the window", symbol=record['symbol']))
        adjusted = raw if adjusted_plan is raw_plan else await in_worker(data.local_rows, adjusted_plan, start, end)
        if not np.array_equal(raw["time"], adjusted["time"]):
            raise MarketError("source_unavailable", t("{symbol}: raw and adjusted sessions differ", symbol=record['symbol']))
        closed_end = min(end, data.closed_until(record, "1d", data.published_through(raw_plan, now_ns())))
        expected = data.bars_between(record, "1d", start, closed_end, series.sessionScope)
        if not allow_missing and bars.length(raw) < expected:
            raise MarketError("no_data", t("{symbol}: {expected} closed sessions in the window have no prices", symbol=record['symbol'], expected=expected - bars.length(raw)), details={"missingPriceEvidence": True})
        daily = SeriesKey(instrument_id, "ohlcv", "last", raw_plan.key.session_scope, "1d")
        times, ratios, dividends = await in_worker(self.market.actions.factors, instrument_id,
                                                  daily if series.adjustment == "split_dividend" or record["venueId"] in ("CN", "TW") else None,
                                                  record["calendarId"],
                                                  start - 1 if series.adjustmentAnchor != "earliest" else None,
                                                  end if series.adjustmentAnchor == "earliest" else None)
        actions = self._actions(record, raw, start, end, ZoneInfo(calendars.timezone(record["calendarId"])))
        source = self.market.store.pointer(raw_plan.key) or {}
        if revision != data.revision(adjusted_plan):
            raise MarketError("conflict", t("The series changed during the read. Retry the request."))
        hk_spread = await in_worker(self._hk_spread_table, record) if record["venueId"] == "HK" else None
        st_by_day: dict[str, bool] = {}
        if record["venueId"] == "CN" and record["assetClass"] == "equity" and not record["symbol"].endswith(".BJ"):
            doc = await in_worker(self.market.research.stored, instrument_id, "st")
            if doc is None and self.market.research.source_for(record, "st"):
                try:
                    doc = await self.market.research.ensure(record, "st", start=start, end=end)
                except MarketError:
                    doc = None
            elif doc is not None and self.market.research.source_for(record, "st"):
                # Ensure any missing 5-year chunks in [start, end) are filled if source is available.
                try:
                    doc = await self.market.research.ensure(record, "st", start=start, end=end)
                except MarketError:
                    pass
            if doc and doc.get("rows"):
                zone = ZoneInfo(calendars.timezone(record["calendarId"]))
                for row in doc["rows"]:
                    raw_d = row.get("date")
                    if raw_d is None:
                        continue
                    d_str = _ns_to_local_date(int(raw_d), zone) if str(raw_d).lstrip("-").isdigit() else str(raw_d)[:10]
                    st_by_day[d_str] = bool(row.get("isST"))
        # Each session's Decimal arithmetic and text (some 2,500 a name over ten years) runs off the event loop: done on it, a
        # 500-name index held the whole Host for tens of seconds in 65 ms pieces (MK-09).
        return await in_worker(self._session_material, record, series, stock, raw, adjusted, times, ratios, dividends,
                               actions, source, revision, hk_spread, st_by_day)

    @staticmethod
    def _session_material(record, series, stock, raw, adjusted, times, ratios, dividends, actions, source, revision,
                          hk_spread: str | None = None, st_by_day: dict[str, bool] | None = None) -> dict:
        raw_times = raw["time"]
        n = len(raw_times)
        price_mult, _volume_mult = bars.multipliers(raw_times, times, ratios, dividends, series.adjustment,
                                                    series.adjustmentAnchor)
        venue = record["venueId"]
        china = venue == "CN"
        taiwan = venue == "TW"
        has_price_limits = china or (taiwan and record["assetClass"] == "equity")
        cal_id = record["calendarId"]
        days, mids, _opens, sched_closes, day_strs_all, open_strs_all, close_strs_all, cal_zone = _schedule_cache(cal_id)

        positions = np.searchsorted(mids, raw_times)
        if n and np.all(positions < len(mids)) and np.array_equal(mids[positions], raw_times):
            dates = days[positions]
        else:
            dates = calendars.trading_day(cal_id, raw_times)
            positions = np.searchsorted(days, dates)
            if np.any(positions == len(days)) or np.any(days[positions] != dates):
                raise MarketError("no_data", t("No exchange session for a stored trading date"))

        contiguous = bool(n > 0 and int(positions[-1]) - int(positions[0]) + 1 == n
                          and np.array_equal(positions, np.arange(int(positions[0]), int(positions[-1]) + 1)))
        if contiguous:
            p0, p1 = int(positions[0]), int(positions[-1]) + 1
            day_strs = day_strs_all[p0:p1]
            open_strs = open_strs_all[p0:p1]
            if np.array_equal(raw["close_time"], sched_closes[p0:p1]):
                close_strs = close_strs_all[p0:p1]
            else:
                close_strs = orjson.dumps(
                    np.ascontiguousarray(raw["close_time"], dtype=np.int64),
                    option=orjson.OPT_SERIALIZE_NUMPY,
                )[1:-1].decode("ascii").split(",")
        elif n:
            pos_list = positions.tolist()
            day_strs = [day_strs_all[p] for p in pos_list]
            open_strs = [open_strs_all[p] for p in pos_list]
            if np.array_equal(raw["close_time"], sched_closes[positions]):
                close_strs = [close_strs_all[p] for p in pos_list]
            else:
                close_strs = orjson.dumps(
                    np.ascontiguousarray(raw["close_time"], dtype=np.int64),
                    option=orjson.OPT_SERIALIZE_NUMPY,
                )[1:-1].decode("ascii").split(",")
        else:
            day_strs, open_strs, close_strs = [], [], []

        raw_ohlc_buf = (
            np.round(
                np.concatenate((
                    np.asarray(raw["open"], dtype=np.float64),
                    np.asarray(raw["high"], dtype=np.float64),
                    np.asarray(raw["low"], dtype=np.float64),
                    np.asarray(raw["close"], dtype=np.float64),
                )),
                9,
            )
            if n
            else np.empty(0, dtype=np.float64)
        )
        ro_f = raw_ohlc_buf[0:n]
        rh_f = raw_ohlc_buf[n:2 * n]
        rl_f = raw_ohlc_buf[2 * n:3 * n]
        rc_f = raw_ohlc_buf[3 * n:4 * n]
        rv_f = np.asarray(raw["volume"], dtype=np.float64)

        same_prices = adjusted is raw or (
            series.adjustment == "raw"
            and np.array_equal(price_mult, np.ones(n, dtype=np.float64))
        )
        unadjusted = bool(same_prices or np.all(price_mult == 1.0))

        # Find the adjusted slice [adj_lo:adj_hi) where price_mult != 1.0 (or adjusted != raw).
        adj_lo = 0
        adj_hi = 0
        adj_ohlc_buf = np.empty(0, dtype=np.float64)
        raw_packed: list[str] = []
        if same_prices:
            ao_f, ah_f, al_f, ac_f, av_f = ro_f, rh_f, rl_f, rc_f, rv_f
            if n:
                raw_packed = _format_prices_fast(raw_ohlc_buf)
                rv_s = _format_volumes(rv_f)
            else:
                rv_s = []
            ao_s = ah_s = al_s = ac_s = av_s = []
            pm_s = ["1"] * n
            err_s = ["0"] * n
            ao_sub = ah_sub = al_sub = ac_sub = av_sub = err_sub_s = []
        else:
            ao_f = np.asarray(adjusted["open"], dtype=np.float64)
            ah_f = np.asarray(adjusted["high"], dtype=np.float64)
            al_f = np.asarray(adjusted["low"], dtype=np.float64)
            ac_f = np.asarray(adjusted["close"], dtype=np.float64)
            av_f = np.asarray(adjusted["volume"], dtype=np.float64)
            non_unit = np.flatnonzero(price_mult != 1.0)
            if len(non_unit):
                adj_lo = int(non_unit[0])
                adj_hi = int(non_unit[-1]) + 1
            elif not (
                np.array_equal(ao_f, ro_f)
                and np.array_equal(ah_f, rh_f)
                and np.array_equal(al_f, rl_f)
                and np.array_equal(ac_f, rc_f)
                and np.array_equal(av_f, rv_f)
            ):
                adj_lo, adj_hi = 0, n
            k = adj_hi - adj_lo
            if n:
                if k == 0:
                    raw_packed = _format_prices_fast(raw_ohlc_buf)
                    rv_s = _format_volumes(rv_f)
                    ao_s = ah_s = al_s = ac_s = av_s = []
                    pm_s = ["1"] * n
                    err_s = ["0"] * n
                    ao_sub = ah_sub = al_sub = ac_sub = av_sub = err_sub_s = []
                    same_prices = True
                    unadjusted = True
                else:
                    raw_packed = _format_prices_fast(raw_ohlc_buf)
                    adj_ohlc_buf = np.concatenate((
                        ao_f[adj_lo:adj_hi], ah_f[adj_lo:adj_hi],
                        al_f[adj_lo:adj_hi], ac_f[adj_lo:adj_hi],
                    ))
                    adj_packed = _format_floats(adj_ohlc_buf)
                    ao_sub = adj_packed[0:k]
                    ah_sub = adj_packed[k:2 * k]
                    al_sub = adj_packed[2 * k:3 * k]
                    ac_sub = adj_packed[3 * k:4 * k]
                    vol_packed = _format_volumes(np.concatenate((rv_f, av_f[adj_lo:adj_hi])))
                    rv_s = vol_packed[0:n]
                    av_sub = vol_packed[n:n + k]
                    pm_s = _format_piecewise_floats(price_mult)
                    pm_sub = price_mult[adj_lo:adj_hi]
                    err_sub = np.maximum(
                        np.maximum(np.abs(ao_f[adj_lo:adj_hi] - ro_f[adj_lo:adj_hi] * pm_sub),
                                   np.abs(ah_f[adj_lo:adj_hi] - rh_f[adj_lo:adj_hi] * pm_sub)),
                        np.maximum(np.abs(al_f[adj_lo:adj_hi] - rl_f[adj_lo:adj_hi] * pm_sub),
                                   np.abs(ac_f[adj_lo:adj_hi] - rc_f[adj_lo:adj_hi] * pm_sub)),
                    )
                    err_sub_s = _format_small_errors(err_sub)
                    if adj_lo == 0 and adj_hi == n:
                        ao_s, ah_s, al_s, ac_s, av_s, err_s = ao_sub, ah_sub, al_sub, ac_sub, av_sub, err_sub_s
                    elif has_price_limits:
                        ao_s = raw_packed[0:adj_lo] + ao_sub + raw_packed[adj_hi:n]
                        ah_s = raw_packed[n:n + adj_lo] + ah_sub + raw_packed[n + adj_hi:2 * n]
                        al_s = raw_packed[2 * n:2 * n + adj_lo] + al_sub + raw_packed[2 * n + adj_hi:3 * n]
                        ac_s = raw_packed[3 * n:3 * n + adj_lo] + ac_sub + raw_packed[3 * n + adj_hi:4 * n]
                        av_s = rv_s[:adj_lo] + av_sub + rv_s[adj_hi:]
                        err_s = ["0"] * adj_lo + err_sub_s + ["0"] * (n - adj_hi)
                    else:
                        ao_s = ah_s = al_s = ac_s = av_s = err_s = []
            else:
                rv_s = []
                ao_s = ah_s = al_s = ac_s = av_s = pm_s = err_s = []
                ao_sub = ah_sub = al_sub = ac_sub = av_sub = err_sub_s = []

        # Axis 1: price increment (CN fixed; US / HK / TW variable tick schedule).
        if china:
            cn_inc_str = _cn_tick(record)
            inc_f = np.full(n, float(cn_inc_str), dtype=np.float64)
            inc_s = [cn_inc_str] * n
        else:
            cn_inc_str = ""
            spread_table = hk_spread if venue == "HK" else (resolve_tw_spread_table(record) if taiwan else None)
            min_raw = np.minimum(np.minimum(ro_f, rh_f), np.minimum(rl_f, rc_f))
            inc_f, inc_s = tick_vec(venue, min_raw, dates, spread_table)
        adj_inc_s = _format_scaled_increments(inc_s, inc_f, price_mult, pm_s, unadjusted)

        # Axis 2: daily price limits (CN all; TW equities; US / HK / TW funds unlimited).
        if has_price_limits:
            step_arr = np.ones(n, dtype=np.float64)
            if len(times):
                step_map: dict[int, float] = {}
                for moment, factor in zip(times.tolist(), (dividends / ratios).tolist(), strict=True):
                    step_map[moment] = step_map.get(moment, 1.0) * factor
                ev_moments = np.asarray(sorted(step_map), dtype=np.int64)
                ev_idx = np.searchsorted(raw_times, ev_moments, side="left")
                for m_val, idx_val in zip(ev_moments.tolist(), ev_idx.tolist(), strict=True):
                    if idx_val < n and int(raw_times[idx_val]) == m_val:
                        step_arr[idx_val] *= step_map[m_val]
                    elif 0 < idx_val < n and int(raw_times[idx_val - 1]) < m_val <= int(raw_times[idx_val]):
                        step_arr[idx_val] *= step_map[m_val]
            listed_date: str | None = None
            days_since_listing: np.ndarray | None = None
            if record.get("listedFrom"):
                listed_ns = int(record["listedFrom"])
                listed_date = _ns_to_local_date(listed_ns, cal_zone)
                listed_dt = np.datetime64(listed_date, "D")
                if len(days) and listed_dt >= days[0]:
                    lp = int(np.searchsorted(days, listed_dt))
                    if lp < len(days):
                        days_since_listing = positions - lp
                elif len(days):
                    cal_gap = int((days[0] - listed_dt).astype("timedelta64[D]").astype(np.int64))
                    days_since_listing = positions + max(cal_gap, 1)
            if china:
                raw_ref_s, raw_lo_s, raw_hi_s, ref_ticks, lo_ticks, hi_ticks, ev_codes, evidences = cn_price_limits_vec(
                    record["symbol"],
                    record["assetClass"],
                    dates,
                    day_strs,
                    rc_f,
                    rh_f,
                    rl_f,
                    step_arr,
                    cn_inc_str,
                    st_by_day,
                    listed_date=listed_date,
                    days_since_listing=days_since_listing,
                    name=record.get("name"),
                )
                scale_int = 1000 if cn_inc_str == "0.001" else 100
            else:
                raw_ref_s, raw_lo_s, raw_hi_s, ref_ticks, lo_ticks, hi_ticks, ev_codes, evidences = tw_price_limits_vec(
                    dates,
                    rc_f,
                    rh_f,
                    rl_f,
                    step_arr,
                    days_since_listing=days_since_listing,
                )
                scale_int = 100
            if unadjusted:
                adj_lo_s = raw_lo_s
                adj_hi_s = raw_hi_s
            else:
                lo_valid = lo_ticks >= 0
                hi_valid = hi_ticks >= 0
                if lo_valid.any():
                    lo_pos = np.flatnonzero(lo_valid)
                    lo_fmt = _format_floats((lo_ticks[lo_pos] / scale_int) * price_mult[lo_pos])
                    adj_lo_s: list[str | None] = [None] * n
                    for p, val_s in zip(lo_pos.tolist(), lo_fmt, strict=True):
                        adj_lo_s[p] = raw_lo_s[p] if price_mult[p] == 1.0 else val_s
                else:
                    adj_lo_s = [None] * n
                if hi_valid.any():
                    hi_pos = np.flatnonzero(hi_valid)
                    hi_fmt = _format_floats((hi_ticks[hi_pos] / scale_int) * price_mult[hi_pos])
                    adj_hi_s: list[str | None] = [None] * n
                    for p, val_s in zip(hi_pos.tolist(), hi_fmt, strict=True):
                        adj_hi_s[p] = raw_hi_s[p] if price_mult[p] == 1.0 else val_s
                else:
                    adj_hi_s = [None] * n
        else:
            if venue == "HK":
                ev_const = t("Hong Kong stocks have no daily fixed percentage limit")
            elif taiwan:
                ev_const = "Taiwan ETF/fund daily price limits not enforced in Phase 1"
            else:
                ev_const = "US listed equities: daily fixed percentage limit not applicable; intraday LULD excluded"
            ref_ticks = lo_ticks = hi_ticks = ev_codes = None

        get_dict = _GET_DICT
        if has_price_limits:
            ro_s = raw_packed[0:n]
            rh_s = raw_packed[n:2 * n]
            rl_s = raw_packed[2 * n:3 * n]
            rc_s = raw_packed[3 * n:4 * n]
            if same_prices:
                sessions = list(map(get_dict, map(
                    _SessionLimitSame,
                    day_strs, open_strs, close_strs, repeat(_IDENTITY_PRICE_MAP),
                    ro_s, rh_s, rl_s, rc_s, rv_s,
                    raw_ref_s, raw_lo_s, raw_hi_s, inc_s, evidences,
                )))
            else:
                pms_all = _build_price_maps(pm_s, err_s)
                sessions = list(map(get_dict, map(
                    _SessionLimitAdj,
                    day_strs, open_strs, close_strs, pms_all,
                    ro_s, rh_s, rl_s, rc_s, ao_s, ah_s, al_s, ac_s,
                    rv_s, av_s, raw_ref_s, raw_lo_s, raw_hi_s,
                    adj_lo_s, adj_hi_s, inc_s, adj_inc_s, evidences,
                )))
        elif same_prices:
            sessions = list(map(get_dict, map(
                _SessionSame,
                day_strs, open_strs, close_strs, repeat(_IDENTITY_PRICE_MAP),
                raw_packed[0:n], raw_packed[n:2 * n], raw_packed[2 * n:3 * n], raw_packed[3 * n:4 * n],
                rv_s, inc_s, repeat(ev_const),
            )))
        else:
            id_pm_rep = repeat(_IDENTITY_PRICE_MAP)
            ev_rep = repeat(ev_const)
            sessions = []
            if adj_lo > 0:
                sessions.extend(map(get_dict, map(
                    _SessionSame,
                    day_strs[:adj_lo], open_strs[:adj_lo], close_strs[:adj_lo], id_pm_rep,
                    raw_packed[0:adj_lo], raw_packed[n:n + adj_lo],
                    raw_packed[2 * n:2 * n + adj_lo], raw_packed[3 * n:3 * n + adj_lo],
                    rv_s[:adj_lo], inc_s[:adj_lo], ev_rep,
                )))
            pms_mid = _build_price_maps(pm_s[adj_lo:adj_hi], err_sub_s)
            sessions.extend(map(get_dict, map(
                _SessionAdj,
                day_strs[adj_lo:adj_hi], open_strs[adj_lo:adj_hi], close_strs[adj_lo:adj_hi], pms_mid,
                raw_packed[adj_lo:adj_hi], raw_packed[n + adj_lo:n + adj_hi],
                raw_packed[2 * n + adj_lo:2 * n + adj_hi], raw_packed[3 * n + adj_lo:3 * n + adj_hi],
                ao_sub, ah_sub, al_sub, ac_sub,
                rv_s[adj_lo:adj_hi], av_sub, inc_s[adj_lo:adj_hi], adj_inc_s[adj_lo:adj_hi], ev_rep,
            )))
            if adj_hi < n:
                sessions.extend(map(get_dict, map(
                    _SessionSame,
                    day_strs[adj_hi:], open_strs[adj_hi:], close_strs[adj_hi:], id_pm_rep,
                    raw_packed[adj_hi:n], raw_packed[n + adj_hi:2 * n],
                    raw_packed[2 * n + adj_hi:3 * n], raw_packed[3 * n + adj_hi:4 * n],
                    rv_s[adj_hi:], inc_s[adj_hi:], ev_rep,
                )))

        series_dict = series.to_dict()
        src_hasher = hashlib.blake2b(
            orjson.dumps({"source": source.get("source"), "revision": revision}, option=orjson.OPT_SORT_KEYS),
            digest_size=32,
        )
        src_hasher.update(memoryview(raw_ohlc_buf))
        source_version = src_hasher.hexdigest()

        meta_without_sessions = {
            **stock,
            "sessions": [],
            "corporateActions": actions,
            "series": series_dict,
            "sourcePriceBasis": "raw",
            "sourceVersion": source_version,
        }
        mat_hasher = hashlib.blake2b(
            orjson.dumps(meta_without_sessions, option=orjson.OPT_SORT_KEYS),
            digest_size=32,
        )
        mat_hasher.update(memoryview(np.ascontiguousarray(raw_times, dtype=np.int64)))
        mat_hasher.update(memoryview(np.ascontiguousarray(raw["close_time"], dtype=np.int64)))
        mat_hasher.update(memoryview(np.ascontiguousarray(price_mult, dtype=np.float64)))
        if not same_prices and len(adj_ohlc_buf):
            mat_hasher.update(memoryview(adj_ohlc_buf))
            mat_hasher.update(memoryview(np.ascontiguousarray(av_f[adj_lo:adj_hi], dtype=np.float64)))
        mat_hasher.update(memoryview(np.ascontiguousarray(rv_f, dtype=np.float64)))
        mat_hasher.update(memoryview(np.ascontiguousarray(inc_f, dtype=np.float64)))
        if has_price_limits and ref_ticks is not None:
            mat_hasher.update(memoryview(ref_ticks))
            mat_hasher.update(memoryview(lo_ticks))
            mat_hasher.update(memoryview(hi_ticks))
            mat_hasher.update(memoryview(ev_codes))
        material_version = mat_hasher.hexdigest()

        return {
            **stock,
            "sessions": sessions,
            "corporateActions": actions,
            "series": series_dict,
            "sourcePriceBasis": "raw",
            "sourceVersion": source_version,
            "acquiredAt": str(now_ns()),
            "materialVersion": material_version,
        }

    def _actions(self, record: dict, raw: bars.Columns, start: int, end: int, zone: ZoneInfo) -> list[dict]:
        """Splits and cash dividends with ex-dates in the window, with the close each dividend step used."""
        doc = self.market.actions.read(record["instrumentId"])
        out = []
        for row in doc["rows"]:
            ex = int(row["exDate"])
            if not start <= ex < end or row["kind"] == "factor":
                continue
            day = _ns_to_local_date(ex, zone)
            dividend = row["kind"] == "cash_dividend"
            evidence = {key: str(value) for key, value in row.items() if value is not None}
            if dividend:
                index = int(np.searchsorted(raw["time"], ex, "left")) - 1
                if index >= 0 and row.get("amount"):
                    close = _price(raw["close"][index])
                    evidence.update(referenceClose=close, referenceDate=_ns_to_local_date(
                        int(raw["time"][index]), zone),
                        dividendFactor=str(1 - Decimal(str(row["amount"])) / Decimal(close)))
            item = {"factId": f"{record['instrumentId']}:{ex}:{row['kind']}", "rowVersion": digest(row),
                    "assetId": record["instrumentId"], "effectiveTime": str(ex),
                    "actionType": "dividend" if dividend else "split",
                    "currency": (row.get("currency") or record.get("currency")) if dividend else None,
                    "exDate": day, "recordDate": row.get("recordDate"), "paymentDate": row.get("payDate"),
                    "listingDate": None, "publishedAt": row.get("knownAt"), "sourceRecord": evidence}
            if dividend:
                item["amount"] = float(row["amount"]) if row.get("amount") else 0.0
            else:
                item["ratio"] = float(row["ratio"])
            out.append(item)
        return out
