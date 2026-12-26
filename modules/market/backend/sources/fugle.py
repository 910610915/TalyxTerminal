"""Fugle's Taiwan stock market data (TWSE and TPEx listings, funds and indices).

The REST API under `https://api.fugle.tw/marketdata/v1.0/stock` authenticates with the
`X-API-KEY` header. Its documented and live-verified responses: 401 (`{"message":"Unauthorized","statusCode":401}`)
for a rejected key, 403 JSON (`{"message":"Forbidden","statusCode":403}`) when the plan does not include the
endpoint, 404 when the symbol or date range holds no data, and 429 with Retry-After when the plan's rate is
exceeded. Non-JSON 403 responses (such as WAF/Cloudflare/proxy blocks) are treated as transient reachability
failures rather than permanently marking the API key unsubscribed.

The historical-candles endpoint allows 60 requests a minute on every plan (free included) and the intraday
endpoints 60 a minute on the free plan (higher on paid plans); `default_rpm` stays at 60 so no plan is overrun.
Rate limits cool Market's source gate immediately so quote polling and history reads pause together.

`/historical/candles/{symbol}` takes `from`/`to` (both included, less than one year apart) and `timeframe`
1/3/5/10/15/30/60 or D, answering `{symbol, type, exchange, market, timeframe, data: [...], sort}`. Daily bars
start 2010-01-04 for listed stocks and 2015-01-05 for indices, and settle by 16:30 Taipei time after the 13:30
close (`publishDelay = PT3H`). Intraday history starts 2023-05-23 and stamps bars at minute start; today's
intraday bars come from `/intraday/candles/{symbol}`, which omits untraded minutes and reports the 13:30 closing
auction as its own row (folded into the final bar slot of the same trading day). Intraday volume is in lots of
1,000 shares for stocks and funds and in traded amount (TWD) for indices; daily volume is in shares.

`/intraday/quote/{symbol}` gives the current quote (last price, change, best five bids/asks, and `lastUpdated`
in Unix microseconds, converted to TALYX nanoseconds). `/intraday/tickers` lists the day's codes per type and
market (`market=TSE`, `market=OTC&exchange=TPEx`, and `type=INDEX` per exchange) without listing dates. TWSE
(`.TW`) and TPEx (`.TWO`) share a single coordinated non-overlapping code pool; codes keep their exchange suffix
to identify the listing board. Warrants, the emerging market (ESB), the innovation board (TIB) and odd lots are
excluded.
"""

from __future__ import annotations

import asyncio
import json
import math
from datetime import UTC, datetime

import numpy as np
from talyx_sdk.i18n import mark, t

from .. import bars, calendars
from ..common import DAY_NS, NS, MarketError, now_ns, ns_of_iso
from ..network import source_name
from .base import History, MeteredSource, coverage, empty_history, row, rpm_setting
from .quotes import make_quote
from .tw_industries import classify_tw_security

_CANONICAL_TO_FUGLE = {"^TWII": "IX0001", "^TPEX": "IX0043"}
_FUGLE_TO_CANONICAL = {"IX0001": "^TWII", "IX0043": "^TPEX"}


def _fugle_symbol(code: str) -> str:
    upper = code.strip().upper()
    if upper in _CANONICAL_TO_FUGLE:
        return _CANONICAL_TO_FUGLE[upper]
    return upper.split(".", 1)[0]

URL = "https://api.fugle.tw/marketdata/v1.0/stock"
SCOPE = {"markets": ["TW"]}
EQUITY_SCOPE = {"markets": ["TW"], "assetClasses": ["equity", "fund"]}
INDEX_SCOPE = {"markets": ["TW"], "assetClasses": ["index"]}
CALENDAR = "XTAI"
# Fugle's intraday timeframes; 60 minutes is not declared, Market builds an hour from the 30-minute bars.
_TIMEFRAMES = {"1m": "1", "3m": "3", "5m": "5", "10m": "10", "15m": "15", "30m": "30"}
_DAILY_FROM = "2010-01-04"
_INDEX_FROM = "2015-01-05"
_INTRADAY_FROM = "2023-05-23"
# One request covers less than a year (Fugle rejects a range of a year or more) and a bounded number of rows.
_DAILY_SPAN_DAYS = 359
_INTRADAY_SPAN = 30 * DAY_NS
_DAILY_ROWS = 260
_INTRADAY_ROWS = {"1m": 8100, "3m": 2700, "5m": 1620, "10m": 810, "15m": 540, "30m": 270}
# The catalog asks each group with its market or exchange named so the answer says which it is. The OTC group
# names its exchange as well: the API answers a lone `market=OTC` against TWSE, which matches no row at all.
_TICKERS = (
    ("EQUITY", {"market": "TSE"}, "TWSE"),
    ("EQUITY", {"market": "OTC", "exchange": "TPEx"}, "TPEx"),
    ("INDEX", {"exchange": "TWSE"}, "TWSE"),
    ("INDEX", {"exchange": "TPEx"}, "TPEx"),
)
_DAILY_DELAY = "PT3H"  # daily bars are published by 16:30 Taipei time, three hours after the 13:30 close
_AUTH_403_HINTS = ("api key", "apikey", "invalid key", "unauthorized", "token", "credential")
_PRICE_FIELDS = ("open", "high", "low", "close")


class FugleSource(MeteredSource):
    default_rpm = 60  # the historical endpoint is 60 requests a minute on every plan; the free intraday plan too
    id = "fugle"
    descriptor = {
        "name": "Fugle",
        "sourceIds": ["fugle"],
        "kinds": ["bars", "quotes", "listings"],
        "assetClasses": ["equity", "fund", "index"],
        "credentials": "required",
        "paid": False,
        "supports": ["catalog", "history"],
        "attribution": "Market data by Fugle (Fugle market data API)",
        "settings": [
            rpm_setting(60),
            {"name": "apiKey", "label": mark("Fugle API key"), "type": "string", "secret": True, "required": True},
        ],
    }
    secret_settings = ("apiKey",)

    def __init__(self, market):
        super().__init__(market)
        self._snapshot_support: dict[str, bool] = {}

    async def configure(self, source_id: str, values: dict) -> dict:
        result = await super().configure(source_id, values)
        if "apiKey" in values:
            self._snapshot_support.clear()
        return result

    async def close(self) -> None:
        self._snapshot_support.clear()
        await super().close()

    async def fetch_snapshot_quotes(self, market: str = "TSE") -> list[dict] | None:
        """Private paid-plan probe/fetch for ``/snapshot/quotes/{TSE,OTC}``.

        Bypasses ``registry.call()`` so HTTP 403 on a free Fugle key is cached locally per
        ``secret_digest`` and NEVER calls ``registry.set_rejected('fugle', 'unsubscribed')``.
        """
        if not self.key_configured:
            return None
        digest = self.secret_digest
        if digest and self._snapshot_support.get(digest) is False:
            return None
        key = await self.secret(self.id, "apiKey")
        if not key:
            return None
        try:
            status, body, _headers = await self.request(
                self.egress.request,
                f"{URL}/snapshot/quotes/{market}",
                headers={"X-API-KEY": key},
                timeout=20,
                accept_status=(403,),
            )
        except MarketError as exc:
            if exc.code == "rate_limited" or exc.status == 429:
                self.market.registry.entry(self.id).gate.cool(exc.retry_at or now_ns() + 60 * NS, exc.message)
            return None
        if status == 403:
            try:
                payload = json.loads(body)
            except ValueError:
                payload = None
            if isinstance(payload, dict) and (payload.get("statusCode") == 403 or isinstance(payload.get("message"), str)):
                if digest:
                    self._snapshot_support[digest] = False
            return None
        try:
            parsed = json.loads(body)
        except ValueError:
            return None
        if isinstance(parsed, dict) and isinstance(parsed.get("data"), list):
            if digest:
                self._snapshot_support[digest] = True
            top_date = parsed.get("date")
            rows = parsed["data"]
            if top_date:
                return [
                    ({**item, "date": top_date} if isinstance(item, dict) and not item.get("date") else item)
                    for item in rows
                ]
            return rows
        return None

    async def supports_snapshot_quotes(self) -> bool:
        """Return whether the configured Fugle key supports paid full-market ``/snapshot/quotes``."""
        if not self.key_configured:
            return False
        digest = self.secret_digest
        if digest and digest in self._snapshot_support:
            return self._snapshot_support[digest]
        rows = await self.fetch_snapshot_quotes("TSE")
        return rows is not None

    async def describe(self, source_id: str) -> dict:
        intraday = [(timeframe, _INTRADAY_FROM, rows) for timeframe, rows in _INTRADAY_ROWS.items()]
        return coverage([
            row(SCOPE, "listings"),
            row(EQUITY_SCOPE, "bars", [("1d", _DAILY_FROM, _DAILY_ROWS)], publish_delay=_DAILY_DELAY),
            row(EQUITY_SCOPE, "bars", intraday),
            row(INDEX_SCOPE, "bars", [("1d", _INDEX_FROM, _DAILY_ROWS)], publish_delay=_DAILY_DELAY),
            row(INDEX_SCOPE, "bars", intraday),
            row(SCOPE, "quotes", live="realtime"),
        ], concurrency=2, rpm=self.rpm, plan="Fugle market data")

    # ── requests ────────────────────────────────────────────────────────────

    async def _get(self, path: str, params: dict | None = None) -> dict:
        key = await self.secret(self.id, "apiKey")
        if not key:
            raise MarketError("unauthorized", t("Fugle needs an API key in its settings"), source_id=self.id)
        try:
            status, body, _headers = await self.request(
                self.egress.request,
                URL + path,
                params=params or {},
                headers={"X-API-KEY": key},
                timeout=60,
                accept_status=(403,),
            )
        except MarketError as exc:
            if exc.code == "rate_limited" or exc.status == 429:
                self.market.registry.entry(self.id).gate.cool(exc.retry_at or now_ns() + 60 * NS, exc.message)
            raise
        if status == 403:
            raise _forbidden_error(self.id, body)
        try:
            parsed = json.loads(body)
        except ValueError as exc:
            raise MarketError(
                "source_unavailable",
                t("{Source} sent data TALYX can't read", Source=source_name(self.id)),
                source_id=self.id,
                details={"reason": "unreadable_json"},
            ) from exc
        if not isinstance(parsed, dict):
            raise MarketError(
                "source_unavailable",
                t("{Source} sent data TALYX can't read", Source=source_name(self.id)),
                source_id=self.id,
                details={"reason": "unreadable_json"},
            )
        return parsed

    # ── the listing directory ───────────────────────────────────────────────

    async def catalog(self, source_id: str, scope: dict, environment: str, cursor: str | None):
        """The day's stocks, funds and indices; no listing dates and no delisted entries."""
        candidates = []
        for kind, params, fallback_exchange in _TICKERS:
            data = await self._get("/intraday/tickers", {"type": kind, **params})
            exchange = data.get("exchange") or fallback_exchange
            if exchange not in ("TWSE", "TPEx"):
                continue
            for item in data.get("data") or []:
                symbol, name = item.get("symbol"), item.get("name")
                if symbol:
                    candidates.append(_listing(kind, exchange, symbol, name))
        return candidates, None

    # ── bars ────────────────────────────────────────────────────────────────

    async def history(self, source_id: str, target, kind: str, timeframe: str | None, price_basis: str,
                      start: int, end: int,
                      archive: tuple[str, int] | None = None) -> History:
        if kind != "bars" or (timeframe != "1d" and timeframe not in _TIMEFRAMES):
            raise MarketError(
                "unsupported",
                t("Fugle gives daily and 1/3/5/10/15/30 minute bars (asked {kind} {timeframe})",
                  kind=kind, timeframe=timeframe),
                source_id=self.id,
            )
        if price_basis != "last":
            raise MarketError("unsupported", t("{Source} only provides last price bars", Source=self.descriptor["name"]), source_id=self.id)
        stop = min(end, now_ns())
        if stop <= start:
            return empty_history("source_has_none")
        calendar = target.instrument["calendarId"]
        code = _fugle_symbol(target.code_at(start))
        if timeframe == "1d":
            return await self._daily(code, calendar, start, stop)
        # Intraday volume counts lots for listed stocks and funds; an index's is the traded amount already.
        lots = target.instrument["assetClass"] in ("equity", "fund")
        return await self._intraday(code, calendar, timeframe, start, stop, lots)

    async def _daily(self, code: str, calendar: str, start: int, stop: int) -> History:
        first = _day(calendar, start)
        last = _day(calendar, stop - 1)
        chunk = min(last, first + np.timedelta64(_DAILY_SPAN_DAYS, "D"))
        next_ = None
        if chunk < last:
            following = int(calendars.local_midnight(calendar, np.asarray([chunk + np.timedelta64(1, "D")]))[0])
            next_ = min(following, stop)
        rows = await self._candles(code, "D", first, chunk)
        columns = bars.window(_daily_columns(rows, calendar), start, next_ if next_ is not None else stop)
        history = History(columns, next=next_)
        if not bars.length(columns):
            history.empty_reason = "source_has_none"
        return history

    async def _intraday(self, code: str, calendar: str, timeframe: str, start: int, stop: int,
                        lots: bool) -> History:
        now = now_ns()
        session = _session(calendar, now)  # today's session, when today trades
        boundary = session[0] if session is not None else None
        if boundary is not None and start >= boundary:
            # Today's session: one answer holds every bar of the day, the forming one dropped below.
            rows = await self._today(code, timeframe)
            columns = bars.window(_intraday_columns(rows, calendar, timeframe, lots), start, stop)
            history = History(columns)
            if not bars.length(columns):
                history.empty_reason = "source_has_none"
            return history
        end = boundary if boundary is not None and boundary > start else stop
        chunk = min(stop, start + _INTRADAY_SPAN, end)
        next_ = chunk if chunk < stop else None
        first = _day(calendar, start)
        last = _day(calendar, chunk - 1)
        # Today's bars come from the intraday endpoint, never from the dated historical one.
        if last >= _day(calendar, now):
            last = _day(calendar, now) - np.timedelta64(1, "D")
        if first > last:
            return History(bars.empty(), next=next_, empty_reason="source_has_none")
        rows = await self._candles(code, _TIMEFRAMES[timeframe], first, last)
        columns = bars.window(_intraday_columns(rows, calendar, timeframe, lots), start, chunk)
        history = History(columns, next=next_)
        if not bars.length(columns):
            history.empty_reason = "source_has_none"
        return history

    async def _candles(self, code: str, timeframe: str, first: np.datetime64, last: np.datetime64) -> list[dict]:
        """One dated-candles request; a range holding no session is an empty answer, not a failure (its 404)."""
        try:
            data = await self._get(
                f"/historical/candles/{code}",
                {
                    "timeframe": timeframe,
                    "from": str(first),
                    "to": str(last),
                    "fields": "open,high,low,close,volume",
                    "sort": "asc",
                },
            )
        except MarketError as exc:
            if exc.code == "not_found":
                return []
            raise
        return data.get("data") or []

    async def _today(self, code: str, timeframe: str) -> list[dict]:
        try:
            data = await self._get(
                f"/intraday/candles/{code}",
                {"timeframe": _TIMEFRAMES[timeframe], "sort": "asc"},
            )
        except MarketError as exc:
            if exc.code == "not_found":
                return []
            raise
        return data.get("data") or []

    # ── quotes ──────────────────────────────────────────────────────────────

    async def quotes(self, source_id: str, targets: list, basis: str) -> dict[str, dict]:
        async def one(target):
            try:
                data = await self._get(f"/intraday/quote/{_fugle_symbol(target.code_at())}")
                return target.instrument["instrumentId"], {"quote": _quote(data)}
            except MarketError as exc:
                # Source-wide failures propagate so Registry cools the 60 RPM gate or records auth/plan rejection.
                if exc.code in ("rate_limited", "unauthorized", "forbidden"):
                    raise
                return target.instrument["instrumentId"], {"problem": exc.problem()}
        return dict(await asyncio.gather(*(one(target) for target in targets)))


def _forbidden_error(source_id: str, body: bytes) -> MarketError:
    """Distinguish Fugle's API JSON 403 (plan/auth) from WAF/Cloudflare/proxy 403 blocks."""
    source = source_name(source_id)
    try:
        payload = json.loads(body)
    except ValueError:
        payload = None
    if isinstance(payload, dict) and (payload.get("statusCode") == 403 or isinstance(payload.get("message"), str)):
        msg = str(payload.get("message") or "").lower()
        if any(hint in msg for hint in _AUTH_403_HINTS):
            return MarketError("unauthorized", t("{Source} rejected the key", Source=source),
                               source_id=source_id, status=403)
        return MarketError("forbidden", t("{Source} needs a paid plan", Source=source),
                           source_id=source_id, status=403, details={"reason": "unsubscribed"})
    return MarketError(
        "source_unavailable",
        t("Can't reach {Source}. Check your network or proxy.", Source=source),
        source_id=source_id,
        status=403,
        details={"reason": "blocked_403"},
    )


def _listing(kind: str, exchange: str, symbol: str, name: str | None) -> dict:
    suffix = ".TW" if exchange == "TWSE" else ".TWO"
    upper = symbol.strip().upper()
    currency = "TWD"
    if kind == "INDEX":
        asset, security = "index", "index"
        code = _FUGLE_TO_CANONICAL.get(upper, upper + suffix)
    else:
        classified = classify_tw_security(upper, name)
        if classified is not None:
            asset, security, currency = classified
        elif upper.startswith("00"):
            asset, security = "fund", "etf"
        else:
            asset, security = "equity", "common_stock"
        code = upper + suffix
    return {
        "type": "listing",
        "market": "TW",
        "code": code,
        "name": name or None,
        "assetClass": asset,
        "securityType": security,
        "currency": currency,
        "mic": "XTAI" if suffix == ".TW" else "ROCO",
        "calendarId": CALENDAR,
    }


def _day(calendar: str, moment: int) -> np.datetime64:
    """The Taipei trading date holding `moment` (a date, not an instant)."""
    return calendars.trading_day(calendar, np.asarray([moment], dtype=np.int64))[0]


def _session(calendar: str, moment: int) -> tuple[int, int] | None:
    """Open and close of the session on the local date holding `moment`; None when that day does not trade."""
    midnight = int(calendars.local_midnight(calendar, np.asarray([_day(calendar, moment)]))[0])
    opens, closes = calendars.bar_grid(calendar, "1m", midnight, midnight + DAY_NS)
    return (int(opens[0]), int(closes[-1])) if len(opens) else None


def _valid_rows(rows: list[dict]) -> list[dict]:
    """Drop rows missing a timestamp or any finite OHLC price (prevents TypeError on null fields and NaN writes)."""
    valid = []
    for item in rows:
        if not item.get("date"):
            continue
        prices = [item.get(name) for name in _PRICE_FIELDS]
        if any(value is None for value in prices):
            continue
        try:
            if not all(math.isfinite(float(value)) for value in prices):
                continue
        except (TypeError, ValueError):
            continue
        valid.append(item)
    return valid


def _volume_float(value) -> float:
    if value is None:
        return 0.0
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return 0.0
    return parsed if math.isfinite(parsed) else 0.0


def _values(rows: list[dict], *, lots: bool) -> dict:
    volume = np.asarray([_volume_float(row.get("volume")) for row in rows], dtype=np.float64)
    if lots:  # intraday volume counts lots of 1,000 shares for a listed stock
        volume = np.round(volume * 1000.0, 4)
    return {
        name: np.asarray([float(row[name]) for row in rows], dtype=np.float64)
        for name in _PRICE_FIELDS
    } | {"volume": volume}


def _daily_columns(rows: list[dict], calendar: str) -> bars.Columns:
    rows = _valid_rows(rows)
    if not rows:
        return bars.empty()
    days = np.asarray([np.datetime64(str(row["date"])[:10], "D") for row in rows])
    opens, closes = calendars.daily_times(calendar, days)
    columns = bars.sort_unique({"time": opens, "close_time": closes, **_values(rows, lots=False)})
    return bars.take(columns, columns["close_time"] <= now_ns())


def _intraday_columns(rows: list[dict], calendar: str, timeframe: str, lots: bool) -> bars.Columns:
    rows = _valid_rows(rows)
    if not rows:
        return bars.empty()
    rows = sorted(rows, key=lambda row: ns_of_iso(str(row["date"])))
    times = np.asarray([ns_of_iso(str(row["date"])) for row in rows], dtype=np.int64)
    # Start the bar grid at the first row's local midnight so a solo or leading 13:30 closing auction row still finds
    # its final session bar slot (e.g. 13:29/13:25/13:00) instead of falling off the grid.
    grid_start = int(calendars.local_midnight(calendar, calendars.trading_day(calendar, times[:1]))[0])
    grid_open, grid_close = calendars.bar_grid(calendar, timeframe, grid_start, int(times[-1]) + 1)
    if not len(grid_open):
        return bars.empty()
    slot = np.searchsorted(grid_open, times, side="right") - 1
    off = slot < 0
    slot = np.clip(slot, 0, len(grid_open) - 1)
    key, close = grid_open[slot], grid_close[slot]
    trading_day = calendars.trading_day(calendar, key)
    # The closing auction's row sits at the session's close on the same trading day, after the last bar's slot.
    auction = (
        (times >= close)
        & (close == calendars.session_closes(calendar, trading_day))
        & (calendars.trading_day(calendar, times) == trading_day)
    )
    off |= (key != times) & ~auction
    if off.any():
        raise MarketError(
            "unsupported",
            t("Fugle's {timeframe} bar at {times} is off the {calendar} bar times",
              timeframe=timeframe, times=_iso(int(times[int(np.flatnonzero(off)[0])])),
              calendar=CALENDAR),
            source_id="fugle",
        )
    columns = bars.group({"time": key, "close_time": close, **_values(rows, lots=lots)}, key, close)
    return bars.take(columns, columns["close_time"] <= now_ns())


def _timestamp_ns(value) -> int | None:
    """Convert Fugle's Unix microsecond timestamp (16 digits) to TALYX Unix nanoseconds."""
    if not value:
        return None
    stamp = int(value)
    if stamp <= 0:
        return None
    return stamp * 1_000


def _quote(data: dict) -> dict:
    # The quote reference defines lastPrice as the last traded price (trial matching included) and closePrice as
    # the closing price; during a session closePrice can still be the previous session's close, so lastPrice
    # answers the quote and closePrice is only its fallback before the first trade (or for indices, which omit
    # lastPrice). Fugle sends 0 when no price exists yet (a best-level price of 0 is a market order), and a TWD
    # stock never trades at 0, so 0 falls back like a missing field.
    last = data.get("lastPrice")
    if not last:
        last = data.get("closePrice") or None
    bids, asks = data.get("bids") or [], data.get("asks") or []
    # A best level priced 0 is a market order, not a price.
    bid = (bids[0].get("price") or None) if bids else None
    ask = (asks[0].get("price") or None) if asks else None
    stamp = data.get("lastUpdated") or data.get("closeTime")
    return make_quote(
        price=last,
        last=last,
        bid=bid,
        ask=ask,
        change=data.get("change"),
        change_percent=data.get("changePercent"),
        basis="previous_session_close" if data.get("previousClose") is not None else None,
        as_of=_timestamp_ns(stamp),
        delayed=False,
    )


def _iso(moment: int) -> str:
    return datetime.fromtimestamp(moment // NS, UTC).isoformat()
