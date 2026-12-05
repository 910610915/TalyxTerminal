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
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

import numpy as np
from talyx_sdk.i18n import t

from vocabulary.instruments import MarketInstrument, MarketSeries, ohlcv_series

from . import bars, calendars
from .common import MarketError, now_ns
from .data import MAX_PAGE, READ_REQUEST_LIMIT, _rebase
from .routing import in_worker
from .sources.hkex import URL as HKEX_LIST
from .sources.precious import precious_price_increment
from .store import DocumentStore, SeriesKey

RULES = "https://www.sse.com.cn/lawandrules/sselawsrules2025/fund/trading/c/c_20260424_10817739.shtml"
TAX = "https://shanxi.chinatax.gov.cn/web/detail/sx-11400-545-1780448"
COMMISSION = "https://www.interactivebrokers.com/en/pricing/commissions-stocks.php"
US_TICK_RELIEF = "https://www.sec.gov/files/rules/exorders/2026/34-105656.pdf"
VERSION = "equity-rules-2026-11-20-v5"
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


def tick(market: str, price: float, day: str, spread_table: str | None = None) -> Decimal:
    """The minimum price step of a US or Hong Kong listing trading at ``price`` on ``day`` (ISO date)."""
    value = Decimal(_price(price))
    if market == "US":
        return Decimal("0.01") if value >= 1 else Decimal("0.0001")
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
                    "evidence": TAX},
                   {"effectiveFrom": "2023-08-28", "effectiveUntil": None, "buyRate": "0", "sellRate": "0.0005",
                    "evidence": TAX}] if china and record["assetClass"] != "fund" else []),
        "limitations": ["Free source histories may omit delisted constituents (survivorship bias).",
                        "Adjusted backtests use simulated share quantities and adjusted notional for cash and fees."]
        + ([] if china else ["US default commission excludes separately billed regulatory/venue fees; "
                             "broker-specific fees require an account override."]),
        "sessions": [],
    }


def hk_terms(record, board, observed):
    fees = "https://www.hkex.com.hk/Services/Rules-and-Forms-and-Fees/Fees/Securities-(Hong-Kong)/Trading/Transaction"
    return {
        "version": VERSION, "currency": record["currency"],
        "orderSize": {"minimum": board["size"], "increment": board["size"], "oddLotSellOnly": True,
                      "oddLotSellAll": True, "effectiveFrom": observed, "evidence": HKEX_LIST},
        "settlement": {"sellAfterTradingDays": 0, "calendarId": record["calendarId"],
                       "evidence": "https://www.hkex.com.hk/Services/Settlement-and-Depository/Settlement"},
        "commission": {"rate": "0.0008", "perShare": "0", "minimum": {"HKD": "18", "CNY": "15",
                                                                         "USD": "2.25"}[record["currency"]],
                       "maximumRate": None, "assumption": t("Hong Kong stock commission assumption"),
                       "evidence": COMMISSION},
        "taxes": [{"effectiveFrom": start, "effectiveUntil": end, "buyRate": rate, "sellRate": rate,
                   "evidence": fees} for start, end, rate in (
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
            if record["identityVersion"] == 2 and record["venueId"] in ("US", "HK") \
                    and record["assetClass"] in ("equity", "fund"):
                # After the sessions: their window may hold the first stored close.
                await self._price_increment(record, item)
            items.append(item)
        return {"items": items, "asOf": str(now_ns())}

    async def _terms(self, record: dict) -> dict:
        item = {"instrumentId": record["instrumentId"], **{name: None for name in FIELDS}, "unavailable": {}}
        if record["identityVersion"] == 2:
            if record["venueId"].lower().startswith("mt5:") or record.get("marketType") == "cfd":
                mt5_entry = self.market.registry.entries.get("mt5")
                cfd = await in_worker(mt5_entry.source.cfd_terms, record) if mt5_entry else None
                if cfd is None:
                    reason = f"No cached MetaTrader 5 specification for {record['symbol']}"
                    item["unavailable"].update({name: reason for name in (*FIELDS, "cfd")})
                    return item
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
                if record["venueId"] == "FX" and record["assetClass"] == "precious_metal":
                    inc = precious_price_increment(record["symbol"])
                    if inc is not None:
                        item["priceIncrement"] = inc
                        item["unavailable"].update({name: reason for name in FIELDS if name != "priceIncrement"})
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
        if board and board.get("spreadTable"):
            return board["spreadTable"]
        sec = record.get("securityType")
        if sec in ("reit", "closed_end_fund", "common_stock", "depositary_receipt"):
            return "01"
        if record.get("assetClass") == "fund":
            return "05"
        return "01"

    async def _price_increment(self, record: dict, item: dict) -> None:
        """US and Hong Kong steps depend on the price: the step at the latest stored daily close."""
        item["priceIncrement"] = None
        latest = await in_worker(self._latest_close, record)
        if latest is None:
            item["unavailable"]["priceIncrement"] = (f"{record['symbol']}'s step depends on its price and no daily "
                                                     "close is stored yet")
            return
        spread_table = await in_worker(self._hk_spread_table, record) if record["venueId"] == "HK" else None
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
        # Fill bars and actions for the window, then read both sides from the same stored rows.
        await data.page(record, series, start=start, end=end, limit=MAX_PAGE)
        raw_series = ohlcv_series(MarketInstrument.from_wire(record), "1d", session_scope=series.sessionScope,
                                  adjustment="raw")
        raw_plan = data.plan(record, raw_series, start, local_only=True)
        adjusted_plan = data.plan(record, series, start, local_only=True)
        raw = await in_worker(data.local_rows, raw_plan, start, end)
        if series.adjustment == "raw":
            await data.fill_actions(raw_plan, start, end, READ_REQUEST_LIMIT, "production")
            adjusted = raw
        else:
            adjusted = await in_worker(data.local_rows, adjusted_plan, start, end)
        if not raw or not bars.length(raw):
            raise MarketError("no_data", t("{symbol}: no closed sessions in the window", symbol=record['symbol']))
        if not np.array_equal(raw["time"], adjusted["time"]):
            raise MarketError("source_unavailable", t("{symbol}: raw and adjusted sessions differ", symbol=record['symbol']))
        closed_end = min(end, data.closed_until(record, "1d", data.published_through(raw_plan, now_ns())))
        expected = data.bars_between(record, "1d", start, closed_end, series.sessionScope)
        if not allow_missing and bars.length(raw) < expected:
            raise MarketError("no_data", t("{symbol}: {expected} closed sessions in the window have no prices", symbol=record['symbol'], expected=expected - bars.length(raw)), details={"missingPriceEvidence": True})
        daily = SeriesKey(instrument_id, "ohlcv", "last", raw_plan.key.session_scope, "1d")
        times, ratios, dividends = await in_worker(self.market.actions.factors, instrument_id,
                                                  daily if series.adjustment == "split_dividend" or record["venueId"] == "CN" else None,
                                                  record["calendarId"],
                                                  start - 1 if series.adjustmentAnchor != "earliest" else None,
                                                  end if series.adjustmentAnchor == "earliest" else None)
        actions = self._actions(record, raw, start, end, ZoneInfo(calendars.timezone(record["calendarId"])))
        source = self.market.store.pointer(raw_plan.key) or {}
        revision = data.revision(adjusted_plan)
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
                    d_str = datetime.fromtimestamp(int(raw_d) / 1e9, zone).date().isoformat() \
                        if str(raw_d).isdigit() else str(raw_d)[:10]
                    st_by_day[d_str] = bool(row.get("isST"))
        # Each session's Decimal arithmetic and text (some 2,500 a name over ten years) runs off the event loop: done on it, a
        # 500-name index held the whole Host for tens of seconds in 65 ms pieces (MK-09).
        return await in_worker(self._session_material, record, series, stock, raw, adjusted, times, ratios, dividends,
                               actions, source, revision, hk_spread, st_by_day)

    @staticmethod
    def _session_material(record, series, stock, raw, adjusted, times, ratios, dividends, actions, source, revision,
                          hk_spread: str | None = None, st_by_day: dict[str, bool] | None = None) -> dict:
        price_mult, _volume_mult = bars.multipliers(raw["time"], times, ratios, dividends, series.adjustment,
                                                    series.adjustmentAnchor)
        china = record["venueId"] == "CN"
        st_map = st_by_day or {}
        steps: dict[int, float] = {}
        for moment, factor in zip(times.tolist(), (dividends / ratios).tolist(), strict=True):
            steps[moment] = steps.get(moment, 1.0) * factor
        days, session_opens, _, _, _ = calendars._schedule(record["calendarId"])
        dates = calendars.trading_day(record["calendarId"], raw["time"])
        positions = np.searchsorted(days, dates)
        if np.any(positions == len(days)) or np.any(days[positions] != dates):
            raise MarketError("no_data", t("No exchange session for a stored trading date"))
        listed_date: str | None = None
        listed_pos: int | None = None
        if record.get("listedFrom"):
            listed_day = calendars.trading_day(record["calendarId"], np.asarray([int(record["listedFrom"])], dtype=np.int64))[0]
            listed_date = str(listed_day)
            lp = int(np.searchsorted(days, listed_day))
            if lp < len(days):
                listed_pos = lp
        sessions = []
        for index in range(bars.length(raw)):
            opened = int(raw["time"][index])
            day = str(dates[index])
            rv = [float(raw[name][index]) for name in ("open", "high", "low", "close")]
            av = [float(adjusted[name][index]) for name in ("open", "high", "low", "close")]
            scale = Decimal(_text(price_mult[index]))
            error = max(abs(Decimal(_text(a)) - Decimal(_price(r)) * scale) for r, a in zip(rv, av, strict=True))
            increment = Decimal(_cn_tick(record)) if china else tick(record["venueId"], min(rv), day, hk_spread)
            reference = None
            raw_lower = raw_upper = None
            adj_lower = adj_upper = None
            if china:
                if index:
                    # The exchange's ex-rights reference: previous close times the day's adjustment step, ROUND_HALF_UP.
                    reference = Decimal(_price(raw["close"][index - 1] * steps.get(opened, 1.0))).quantize(
                        increment, rounding=ROUND_HALF_UP
                    )
                days_since_listing = int(positions[index]) - listed_pos if listed_pos is not None else None
                raw_lower, raw_upper, evidence = cn_price_limits(
                    record["symbol"],
                    record["assetClass"],
                    day,
                    reference,
                    increment,
                    st_map.get(day),
                    listed_date=listed_date,
                    trading_days_since_listing=days_since_listing,
                    raw_high=Decimal(_price(rv[1])),
                    raw_low=Decimal(_price(rv[2])),
                    name=record.get("name"),
                )
                if raw_lower is not None and raw_upper is not None:
                    adj_lower = str(raw_lower * scale)
                    adj_upper = str(raw_upper * scale)
            elif record["venueId"] == "HK":
                evidence = t("Hong Kong stocks have no daily fixed percentage limit")
            else:
                evidence = "US listed equities: daily fixed percentage limit not applicable; intraday LULD excluded"
            sessions.append({
                "sessionDate": day, "openAt": str(int(session_opens[positions[index]])), "closeAt": str(int(raw["close_time"][index])),
                "priceMap": {"scale": str(scale), "offset": "0", "maxError": str(error)},
                "rawOHLC": [_price(x) for x in rv], "adjustedOHLC": [_text(x) for x in av],
                "sourceOHLC": [_price(x) for x in rv], "rawRestorationFactor": "1",
                "rawVolume": _text(raw["volume"][index]), "adjustedVolume": _text(adjusted["volume"][index]),
                "rawReference": None if reference is None else str(reference),
                "rawLower": None if raw_lower is None else str(raw_lower),
                "rawUpper": None if raw_upper is None else str(raw_upper),
                "lower": adj_lower, "upper": adj_upper, "rawPriceIncrement": str(increment),
                "priceIncrement": str(increment * scale),
                "priceLimitEvidence": evidence,
            })
        material = {**stock, "sessions": sessions, "corporateActions": actions, "series": series.to_dict(),
                    "sourcePriceBasis": "raw",
                    "sourceVersion": digest({"source": source.get("source"), "revision": revision,
                                             "sessions": [s["rawOHLC"] for s in sessions]}),
                    "acquiredAt": str(now_ns())}
        material["materialVersion"] = digest({key: value for key, value in material.items() if key != "acquiredAt"})
        return material

    def _actions(self, record: dict, raw: bars.Columns, start: int, end: int, zone: ZoneInfo) -> list[dict]:
        """Splits and cash dividends with ex-dates in the window, with the close each dividend step used."""
        doc = self.market.actions.read(record["instrumentId"])
        out = []
        for row in doc["rows"]:
            ex = int(row["exDate"])
            if not start <= ex < end or row["kind"] == "factor":
                continue
            day = datetime.fromtimestamp(ex / 1e9, zone).date().isoformat()
            dividend = row["kind"] == "cash_dividend"
            evidence = {key: str(value) for key, value in row.items() if value is not None}
            if dividend:
                index = int(np.searchsorted(raw["time"], ex, "left")) - 1
                if index >= 0 and row.get("amount"):
                    close = _price(raw["close"][index])
                    evidence.update(referenceClose=close, referenceDate=datetime.fromtimestamp(
                        int(raw["time"][index]) / 1e9, zone).date().isoformat(),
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
