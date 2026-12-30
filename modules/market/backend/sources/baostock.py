"""Baostock: the A-share list with delisted stocks, daily and 5/15/30/60-minute bars,
adjustment factors with their dividend details, CSRC industries and quarterly share counts.

Facts this code relies on (measured 11-09 and 11-10): the library speaks a line protocol
over one TCP connection to port 10030 and keeps the socket in module globals, so Market
holds one session for the process, logs in once and runs every query on one thread, one
at a time (``network.patch_baostock`` tunnels the connection through the proxy). Queries
page by 2,000 rows inside the library. The list (``query_stock_basic``) has delisted
stocks with ipoDate and outDate and no Beijing listings. Minute bars start 2020-01-02 and
are labelled by their end time (Beijing time); suspended days come back as rows with
tradestatus 0 and empty prices. ``query_adjust_factor`` gives every ex-date's cumulative
factors in one request; ``query_dividend_data`` gives one year's cash and stock
dividends; ``query_stock_industry(date=…)`` gives the whole market's CSRC industry at a
date in one query; share counts come only per stock and quarter (``query_profit_data``).
After an A-share code change both codes carry the full history and the new code's
ipoDate is the old one's (000043 → 001914): ``after_catalog`` finds such pairs and has
Market merge them.
"""

from __future__ import annotations

import asyncio
import json
import math
import sys
import zlib
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from time import monotonic

from filelock import FileLock, Timeout
from typing import Any

import numpy as np
from talyx_sdk.i18n import t

from vocabulary.identity import timeframe_nanoseconds

from .. import bars, calendars, network
from ..codes import baostock_code
from ..common import DAY_NS, NS, MarketError, now_ns
from ..financials_norm import (
    DerivedPoint,
    MissingKnownAtTracker,
    ResearchPayload,
    YtdPoint,
    compute_yoy_series,
    derive_ytd_series,
    format_metric_value,
    local_day_start_ns,
    normalize_known_at_ns,
    parse_date,
    values_close,
)
from ..routing import in_worker
from .base import History, Source, coverage, empty_history, row
from .fundamentals_common import compute_standard_ratios, pack_financials_payload, parse_float
from .indices import CN_INDICES, cn_indices

CALENDAR = "XSHG"
SH_TZ = "Asia/Shanghai"
SCOPE = {"markets": ["CN"]}
_QUARTER_BY_MONTH = {3: 1, 6: 2, 9: 3, 12: 4}
_BAOSTOCK_META_COLS = frozenset({"code", "pubDate", "statDate"})
_BAOSTOCK_ENDPOINTS: tuple[tuple[str, str], ...] = (
    ("profit", "query_profit_data"),
    ("growth", "query_growth_data"),
    ("balance", "query_balance_data"),
    ("cashflow", "query_cash_flow_data"),
    ("dupont", "query_dupont_data"),
)
_FREQUENCY = {"5m": "5", "15m": "15", "30m": "30", "1h": "60", "1d": "d"}
_MINUTES_FROM = "2020-01-02"
_MINUTE_SPAN = 366 * DAY_NS
_DAILY_SPAN = 5 * 366 * DAY_NS
_QUERY_TIMEOUT_SEC = 30.0
_LOST = {"10001001", "10002001", "10002002", "10002003", "10002004", "10002005", "10002006", "10002007",
         "10002008"}
_TYPES = {"1": ("equity", "common_stock"), "2": ("index", "index"), "5": ("fund", "etf")}
CODE_CHANGE = "code_change"
# Daily rows compared on both codes of a candidate code change: the weeks before the old code ended.
_CHECK_DAYS = 20


class _Lost(Exception):
    """The Baostock connection answered nothing."""


def _send_message(message: str) -> str:
    from baostock.common import contants as protocol
    from baostock.common import context

    sock = context.default_socket
    if hasattr(sock, "settimeout"):
        sock.settimeout(_QUERY_TIMEOUT_SEC)
    sock.sendall((message + "\n").encode())
    frame = bytearray()
    while not frame.endswith(b"<![CDATA[]]>\n"):
        try:
            chunk = sock.recv(8192)
        except TimeoutError as exc:
            raise _Lost() from exc
        if not chunk:
            raise _Lost()
        frame.extend(chunk)
    header = frame[:protocol.MESSAGE_HEADER_LENGTH].decode()
    _, kind, size = header.split(protocol.MESSAGE_SPLIT)[:3]
    if kind in protocol.COMPRESSED_MESSAGE_TYPE_TUPLE:
        start = protocol.MESSAGE_HEADER_LENGTH
        return header + zlib.decompress(frame[start:start + int(size)]).decode()
    return frame.decode()


def _quiet(*_args, **_kwargs) -> None:
    return None


class BaostockClient:
    """One Baostock session for the process: one login, one query at a time, on one thread."""

    def __init__(self, route_resolver=None, *, root: Path | None = None):
        # Baostock has one global socket. Hold a lease for the whole session, not
        # just login. Other processes sharing this data directory use the backup.
        self._lease = FileLock(str(root / 'baostock.session.lock'), thread_local=False) if root else None
        self._refusal = root / 'baostock.refused' if root else None
        self._retry_ns = 0
        self._network_until = 0.0
        self._executor = ThreadPoolExecutor(1, thread_name_prefix="talyx-baostock")
        self._logged_in = False
        self._route_resolver = route_resolver

    async def query(self, name: str, *args) -> tuple[list[str], list[list[str]]]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, self._run, name, args)

    def _reset_connection_sync(self) -> None:
        if self._lease is not None and not self._lease.is_locked:
            return
        try:
            self._disconnect()
        finally:
            if self._lease is not None:
                self._lease.release()

    def _disconnect(self) -> None:
        self._logged_in = False
        if "baostock.common.context" in sys.modules:
            ctx = sys.modules["baostock.common.context"]
            sock = getattr(ctx, "default_socket", None)
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
                ctx.default_socket = None

    def reset_connection(self) -> None:
        """Close Baostock's shared socket serially on its single-thread executor."""
        self._executor.submit(self._reset_connection_sync).result()

    async def reset_connection_async(self) -> None:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(self._executor, self._reset_connection_sync)

    def _prepare(self):
        import baostock
        import baostock.util.socketutil as socketutil

        network.patch_baostock(route_resolver=self._route_resolver)
        for name, module in list(sys.modules.items()):
            if name.startswith("baostock") and module is not None:
                module.print = _quiet  # the library prints progress and errors to stdout
        socketutil.send_msg = _send_message
        return baostock

    def _run(self, name: str, args: tuple):
        if self._network_until > monotonic():
            raise MarketError("source_unavailable", "Baostock 暂停重试", source_id="baostock")
        if self._lease is not None and not self._lease.is_locked:
            try:
                self._lease.acquire(timeout=0)
            except (Timeout, OSError) as exc:
                raise MarketError("source_unavailable", "Baostock 会话被占用", source_id="baostock") from exc
        try:
            if self._refusal and not self._logged_in and not self._retry_ns:
                try:
                    self._retry_ns = int(self._refusal.read_text(encoding="ascii"))
                except (OSError, ValueError):
                    pass
            if self._retry_ns > now_ns():
                raise MarketError("forbidden", "Baostock 访问受限，已暂停重试", source_id="baostock",
                                  retry_at=self._retry_ns)
            self._retry_ns = 0
            return self._query_sync(name, args)
        except MarketError as exc:
            if exc.code == "source_unavailable":
                self._network_until = monotonic() + 60
            if exc.code in ("source_unavailable", "forbidden"):
                self._reset_connection_sync()
            raise
        except BaseException:
            self._reset_connection_sync()
            raise

    def _refused(self, code, message):
        if code == "10001011":
            self._retry_ns = now_ns() + 12 * 3600 * NS
            if self._refusal:
                try:
                    self._refusal.write_text(str(self._retry_ns), encoding="ascii")
                except OSError:
                    pass
            return MarketError("forbidden", f"Baostock 10001011: {message}", source_id="baostock",
                               retry_at=self._retry_ns)
        return _error(code, message)

    def _query_sync(self, name: str, args: tuple):
        baostock = self._prepare()
        for attempt in (0, 1):
            try:
                if not self._logged_in:
                    result = baostock.login()
                    if result.error_code != "0":
                        raise self._refused(result.error_code, result.error_msg)
                    self._logged_in = True
                result = getattr(baostock, name)(*args)
                rows = []
                if result.error_code == "0":
                    while result.next():
                        rows.append(result.get_row_data())
                    if result.error_code == "0":
                        return list(result.fields or []), rows
                if result.error_code in _LOST and attempt == 0:
                    self._logged_in = False
                    continue
                raise self._refused(result.error_code, result.error_msg)
            except (_Lost, OSError) as exc:
                self._logged_in = False
                if attempt == 0:
                    continue
                raise MarketError("source_unavailable", t("Can't reach {Source}. Check your network or proxy.", Source="Baostock"),
                                  source_id="baostock") from exc
        raise MarketError("source_unavailable", t("Baostock gave no answer"), source_id="baostock")

    def close(self) -> None:
        if self._lease is not None:
            self._executor.submit(self._reset_connection_sync)
        self._executor.shutdown(wait=False)


def _error(code: str, message: str) -> MarketError:
    if code in ("10004011", "10004015"):
        return MarketError("not_found", t("Baostock: {message}", message=message), source_id="baostock")
    if code in ("10001006", "10001011"):
        return MarketError("forbidden", t("Baostock: {message}", message=message), source_id="baostock")
    return MarketError("source_unavailable", t("Baostock {code}: {message}", code=code, message=message), source_id="baostock")


def market_code(bcode: str) -> str:
    exchange, number = bcode.split(".")
    return f"{number}.{exchange.upper()}"


def day_ns(text: str) -> int:
    """A Beijing trading date as its local midnight."""
    return int(calendars.local_midnight(CALENDAR, np.asarray([np.datetime64(text, "D")]))[0])


def _date_text(moment: int) -> str:
    """The Beijing date holding ``moment``."""
    return str((np.datetime64(moment + 8 * 3600 * NS, "ns")).astype("datetime64[D]"))


def _float(values: list[str]) -> np.ndarray:
    return np.asarray([np.nan if v in ("", None) else float(v) for v in values], dtype=np.float64)


class BaostockSource(Source):
    id = "baostock"
    estimated_rows_per_sec = 2_200.0
    # Gate(rpm=30) caps each research_part at 2.0 s/part (5-endpoint RTT ~0.44 s + Gate pacing).
    research_requests_per_part: dict[str, int] = {"financials": 5, "shares": 1}
    research_seconds_per_part: dict[str, float] = {"financials": 2.0, "shares": 2.0}
    research_pit_flags: dict[str, tuple[bool, bool]] = {"financials": (True, False), "shares": (True, False)}
    descriptor = {"name": "Baostock", "sourceIds": ["baostock"],
                  "kinds": ["listings", "bars", "actions", "classification", "shares", "financials", "members", "st"],
                  "assetClasses": ["equity", "fund", "index"], "credentials": "none", "paid": False,
                  "supports": ["catalog", "history", "research"]}

    def __init__(self, market):
        super().__init__(market)
        self.client = BaostockClient(route_resolver=self.egress.resolver_for("baostock"), root=getattr(market, "root", None))
        self._basic: list[list[str]] | None = None
        self._pending_shares: dict[str, dict[str, list[dict[str, str]]]] = {}
        self._share_flush_tasks: dict[str, asyncio.Task[None]] = {}

    async def describe(self, source_id: str) -> dict:
        minutes = [(tf, _MINUTES_FROM, 12000) for tf in ("5m", "15m", "30m", "1h")]
        fin_pit, fin_stat = self.research_pit_flags["financials"]
        sh_pit, sh_stat = self.research_pit_flags["shares"]
        return coverage([
            row(SCOPE, "listings", delisted=True),
            row(SCOPE, "bars", [*minutes, ("1d", "1990-12-19", 100000)], delisted=True),
            row(SCOPE, "actions", [("1d", "1990-12-19", 100000)], delisted=True),
            row(SCOPE, "classification", delisted=True),
            row({"markets": ["CN"], "assetClasses": ["index"]}, "members", point_in_time=True),
            row(SCOPE, "shares", [("1d", "2007-03-31", 1)], delisted=True, point_in_time=sh_pit, statutory_lag=sh_stat),
            row(
                {"markets": ["CN"], "assetClasses": ["equity"]},
                "financials",
                [("1d", "2007-03-31", 1)],
                delisted=True,
                point_in_time=fin_pit,
                statutory_lag=fin_stat,
                completeness="partial",
            ),
            row(SCOPE, "st", [("1d", "1990-12-19", 100000)], delisted=True, point_in_time=True),
        ], concurrency=1, rpm=30)

    async def reset_network(self, source_id: str) -> None:
        await self.client.reset_connection_async()

    async def close(self) -> None:
        self.client.close()

    # ── list ────────────────────────────────────────────────────────────────

    async def catalog(self, source_id: str, scope: dict, environment: str, cursor: str | None):
        _fields, rows = await self.client.query("query_stock_basic")
        self._basic = rows
        changes = await in_worker(self.market.identity.segments_of, "CN", CODE_CHANGE)
        merged_old = {old for old, value in changes.items() if value.get("newCode")}
        starts = {value["newCode"]: value["until"] for value in changes.values() if value.get("newCode")}
        candidates = []
        for bcode, name, ipo, out, kind, status in (r[:6] for r in rows):
            if kind not in _TYPES or bcode in merged_old:
                continue
            asset, security = _TYPES[kind]
            code = market_code(bcode)
            start = day_ns(ipo) if ipo else None
            until = day_ns(out) if out and status == "0" else None
            listed = start
            if bcode in starts:
                start = int(starts[bcode])  # the new code of a code change starts where the old one ended
            candidates.append({
                "type": "listing", "market": "CN", "code": code, "name": name, "assetClass": asset,
                "securityType": security, "currency": "CNY", "mic": "XSHG" if code.endswith(".SH") else "XSHE",
                "calendarId": CALENDAR, "sourceKey": bcode,
                "codeFrom": None if start is None else str(start), "codeUntil": None if until is None else str(until),
                "listedFrom": None if listed is None else str(listed),
                "delistedAt": None if until is None else str(until)})
        return candidates, None

    # ── code changes ────────────────────────────────────────────────────────

    async def after_catalog(self, source_id: str, venue: str, family: str) -> None:
        """Find A-share code changes: a delisted code and a listed one with the same listing date whose
        daily rows before the old code ended are the same. They become one instrument."""
        if venue != "CN" or not self._basic:
            return
        rows = self._basic
        checked = await in_worker(self.market.identity.segments_of, "CN", CODE_CHANGE)
        listed: dict[str, list[str]] = {}
        for item in rows:
            if item[4] == "1" and item[5] == "1" and item[2]:
                listed.setdefault(item[2], []).append(item[0])
        for bcode, name, ipo, out, kind, status in (r[:6] for r in rows):
            if kind != "1" or status != "0" or not out or not ipo or bcode in checked:
                continue
            if "退" in name:  # delisted for cause, not a code change
                continue
            found = None
            if listed.get(ipo):
                found = await self._same_rows(bcode, listed[ipo], out)
            value = {"newCode": found, "until": str(day_ns(out)), "listedFrom": str(day_ns(ipo))}
            await in_worker(self.market.identity.save_code_change, "CN", bcode, value)
            if found:
                await self._merge(bcode, found, value)

    async def _same_rows(self, old: str, candidates: list[str], out: str) -> str | None:
        end = (date.fromisoformat(out) - timedelta(days=1)).isoformat()
        begin = (date.fromisoformat(out) - timedelta(days=_CHECK_DAYS)).isoformat()
        fields = "date,open,high,low,close,volume,tradestatus"
        _f, rows = await self.client.query("query_history_k_data_plus", old, fields, begin, end, "d", "3")
        reference = {r[0]: r[1:6] for r in rows if r[6] == "1"}
        if not reference:
            return None
        for candidate in candidates:
            _f, other = await self.client.query("query_history_k_data_plus", candidate, fields, begin, end, "d", "3")
            mine = {r[0]: r[1:6] for r in other if r[6] == "1"}
            if mine == reference:
                return candidate
        return None

    async def _merge(self, old: str, new: str, value: dict) -> None:
        identity = self.market.identity
        old_id = await in_worker(identity.find_source_key, self.id, old)
        new_id = await in_worker(identity.find_source_key, self.id, new)
        if old_id is None or new_id is None or old_id == new_id:
            return
        until = int(value["until"])
        periods = [(market_code(old), int(value["listedFrom"]), until), (market_code(new), until, None)]
        await self.market.merge_listings(new_id, old_id, market="CN", periods=periods)

    # ── history ─────────────────────────────────────────────────────────────

    async def history(self, source_id: str, target, kind: str, timeframe: str | None, price_basis: str,
                      start: int, end: int,
                      archive: tuple[str, int] | None = None) -> History:
        code = baostock_code(target.code_at(start))
        if kind == "actions":
            return await self._actions(code, start, end)
        if kind != "bars" or timeframe not in _FREQUENCY:
            raise MarketError("unsupported", t("{Source} doesn't provide {kind}", Source=self.descriptor["name"], kind=t(kind.replace("_", " "))), source_id=self.id)
        if price_basis != "last":
            raise MarketError("unsupported", t("{Source} only provides last price bars", Source=self.descriptor["name"]), source_id=self.id)
        now = now_ns()
        stop = min(end, now)
        if timeframe == "1d":
            if stop <= start:
                return empty_history("source_has_none")
            chunk_end = min(stop, start + _DAILY_SPAN)
            fields = "date,open,high,low,close,volume,amount,tradestatus"
            _f, rows = await self.client.query("query_history_k_data_plus", code, fields, _date_text(start),
                                               _date_text(chunk_end - 1), "d", "3")
            rows = [r for r in rows if len(r) >= 7 and r[-1] == "1" and r[4]]
            columns = self._daily(rows)
            history = History(bars.window(columns, start, chunk_end),
                              next=chunk_end if chunk_end < stop else None)
            if not bars.length(history.columns) and history.next is None:
                history.empty_reason = "source_has_none"
            return history
        first = day_ns(_MINUTES_FROM)
        if stop <= first:
            return empty_history("source_has_none")
        begin = max(start, first)
        chunk_end = min(stop, begin + _MINUTE_SPAN)
        fields = "date,time,open,high,low,close,volume,amount"
        _f, rows = await self.client.query("query_history_k_data_plus", code, fields, _date_text(begin),
                                           _date_text(chunk_end - 1), _FREQUENCY[timeframe], "3")
        columns = bars.window(self._minutes(rows, timeframe), begin, chunk_end)
        history = History(columns, next=chunk_end if chunk_end < stop else None)
        if not bars.length(columns) and history.next is None:
            history.empty_reason = "source_has_none"
        return history

    def _daily(self, rows: list[list[str]]) -> bars.Columns:
        if not rows:
            return bars.empty()
        days = np.asarray([np.datetime64(r[0], "D") for r in rows])
        opens, closes = calendars.daily_times(CALENDAR, days)
        columns = {"time": opens, "close_time": closes}
        for index, name in enumerate(("open", "high", "low", "close", "volume"), start=1):
            columns[name] = _float([r[index] for r in rows])
        if all(len(r) >= 8 for r in rows):
            turnover = _float([r[6] for r in rows])
            if not np.isnan(turnover).all():
                columns["turnover"] = turnover
        return bars.sort_unique(columns)

    def _minutes(self, rows: list[list[str]], timeframe: str) -> bars.Columns:
        rows = [r for r in rows if r[5]]
        if not rows:
            return bars.empty()
        step = timeframe_nanoseconds(timeframe)
        # Labels are the bar's end in Beijing time (UTC+8, no daylight saving since 1991).
        local = np.asarray([np.datetime64(f"{t[0:4]}-{t[4:6]}-{t[6:8]}T{t[8:10]}:{t[10:12]}:{t[12:14]}", "ns")
                            for t in (r[1] for r in rows)]).astype(np.int64)
        close_times = local - 8 * 3600 * NS
        columns = {"time": close_times - step, "close_time": close_times}
        for index, name in enumerate(("open", "high", "low", "close", "volume"), start=2):
            columns[name] = _float([r[index] for r in rows])
        if all(len(r) >= 8 for r in rows):
            turnover = _float([r[7] for r in rows])
            if not np.isnan(turnover).all():
                columns["turnover"] = turnover
        columns = bars.sort_unique(columns)
        return bars.take(columns, columns["close_time"] <= now_ns())

    async def _actions(self, code: str, start: int, end: int) -> History:
        """Ex-dates with Baostock's own factor, split from its dividend details: ``factor`` rows carry the
        stock-dividend ratio and the remaining (cash) factor; cash and stock dividend rows are kept for reading."""
        # Ex-dates are stamped at Beijing midnight. The wire API takes inclusive dates.
        first = date.fromisoformat(_date_text(start + DAY_NS - 1))
        last = date.fromisoformat(_date_text(min(end, now_ns() + 1) - 1))
        rows: list[dict] = []
        factors = []
        if first <= last:
            _, factors = await self.client.query("query_adjust_factor", code, first.isoformat(), last.isoformat())
        previous = None
        if factors:
            # The feed returns cumulative back factors. An event at the left edge needs one predecessor.
            # Ordinary days without an event never enter this lookup.
            stop = first
            floor = date(1990, 1, 1)
            stride = 366
            while stop > floor:
                begin = max(floor, stop - timedelta(days=stride))
                _, prior = await self.client.query("query_adjust_factor", code, begin.isoformat(),
                                                   (stop - timedelta(days=1)).isoformat())
                if prior:
                    previous = float(prior[-1][3])
                    break
                stop = begin
                stride *= 2
        events = []
        for item in factors:
            back = float(item[3])
            if previous is not None and back > 0:
                events.append((item[1], previous / back))
            previous = back
        events = [(day, multiplier) for day, multiplier in events if start <= day_ns(day) < end]
        details: dict[str, list[str]] = {}
        for year in sorted({day[:4] for day, _m in events}):
            _f, dividends = await self.client.query("query_dividend_data", code, year, "operate")
            for item in dividends:
                if item[6]:
                    details[item[6]] = item
        for day, multiplier in events:
            ex = str(day_ns(day))
            detail = details.get(day)
            ratio = 1.0
            if detail is not None:
                ratio = 1.0 + _number(detail[11]) + _number(detail[13])
                cash = _number(detail[9])
                if cash:
                    rows.append({"exDate": ex, "kind": "cash_dividend", "ratio": None, "amount": _text(cash),
                                 "currency": "CNY", "recordDate": _day_text(detail[5]), "payDate": _day_text(detail[7]),
                                 "knownAt": ex})
                if ratio != 1.0:
                    rows.append({"exDate": ex, "kind": "stock_dividend", "ratio": _text(ratio), "amount": None,
                                 "knownAt": ex})
            rows.append({"exDate": ex, "kind": "factor", "ratio": _text(ratio),
                         "dividendFactor": _text(round(multiplier * ratio, 10)), "basis": "source", "knownAt": ex})
        history = History(bars.empty(("time",)))
        history.extra["actions"] = sorted(rows, key=lambda r: (int(r["exDate"]), r["kind"]))
        return history

    # ── research ────────────────────────────────────────────────────────────

    async def research(self, source_id: str, target, kind: str) -> list[dict]:
        code = baostock_code(target.code_at())
        if kind == "classification":
            _f, rows = await self.client.query("query_stock_industry", code, "")
            return [_industry_row(item)[1] for item in rows]
        raise MarketError("unsupported", t("Baostock gives {kind} only in parts", kind=kind), source_id=source_id)

    def indices(self, source_id: str) -> list[dict]:
        return cn_indices(self.market.identity)

    def research_parts(self, source_id: str, target, kind: str, start: int | None, end: int | None) -> list[str] | None:
        """Share counts come per quarter: one part (and one request) per quarter in [start, end)."""
        if kind == "members":
            if target.code_at() not in CN_INDICES:
                raise MarketError("unsupported", t("No member history for {symbol}", symbol=target.code_at()))
            stop = date.fromisoformat(_date_text(min(end or now_ns(), now_ns()) - 1))
            first = start if start is not None else int(target.instrument.get("listedFrom") or day_ns("2004-01-02"))
            begin = date.fromisoformat(_date_text(first))
            monday = begin - timedelta(days=begin.weekday())
            all_mondays = [monday + timedelta(days=i) for i in range(0, (stop - monday).days + 1, 7)]
            if len(all_mondays) <= 6:
                return [day.isoformat() for day in all_mondays]
            # Long spans: sample monthly (first Monday of each month) plus all Mondays in June/December
            # semi-annual rebalance months and the window endpoints, encoding span length in days when > 7.
            sampled: list[date] = []
            seen_months: set[tuple[int, int]] = set()
            for idx, day in enumerate(all_mondays):
                ym = (day.year, day.month)
                if idx == 0 or idx == len(all_mondays) - 1 or day.month in (6, 12) or ym not in seen_months:
                    sampled.append(day)
                    seen_months.add(ym)
            parts: list[str] = []
            for idx, day in enumerate(sampled):
                span_days = (sampled[idx + 1] - day).days if idx + 1 < len(sampled) else 7
                parts.append(day.isoformat() if span_days == 7 else f"{day.isoformat()}:{span_days}")
            return parts
        if kind == "st":
            if target.code_at().endswith(".BJ"):
                return []
            stop = min(end or now_ns(), now_ns())
            first = int(target.instrument["listedFrom"]) if target.instrument.get("listedFrom") else day_ns("1990-12-19")
            begin = max(start if start is not None else first, first, day_ns("1990-12-19"))
            if stop <= begin:
                return []
            start_year = date.fromisoformat(_date_text(begin)).year
            end_year = date.fromisoformat(_date_text(stop - 1)).year
            parts = []
            y = start_year
            while y <= end_year:
                y2 = min(y + 4, end_year)
                parts.append(f"{y}..{y2}")
                y = y2 + 1
            return parts
        if kind not in ("shares", "financials"):
            return None
        if kind == "financials" and target.code_at().endswith(".BJ"):
            return []
        stop = min(end or now_ns(), now_ns())
        if stop <= 0:
            return []
        floor_day = date(2007, 1, 1)
        if target.instrument.get("listedFrom"):
            listed_day = date.fromisoformat(_date_text(int(target.instrument["listedFrom"])))
            floor_day = max(floor_day, listed_day)
        if kind == "financials" and start is not None:
            # Automatically extend start back 5 quarters so TTM & YoY at `start`'s quarter are non-null.
            req_day = date.fromisoformat(_date_text(start))
            q_idx = req_day.year * 4 + (req_day.month - 1) // 3 - 5
            w_year, w_q0 = divmod(q_idx, 4)
            warmup_day = date(w_year, w_q0 * 3 + 1, 1)
            begin_day = max(warmup_day, floor_day)
        else:
            default_lookback_years = 5 if kind == "financials" else 2
            begin_ns = start if start is not None else stop - default_lookback_years * 365 * DAY_NS
            begin_day = max(date.fromisoformat(_date_text(begin_ns)), floor_day)
        today_day = date.fromisoformat(_date_text(now_ns()))
        stop_day = date.fromisoformat(_date_text(stop - 1))
        max_quarter_end = min(today_day, stop_day)
        parts = []
        year, quarter = begin_day.year, (begin_day.month - 1) // 3 + 1
        while True:
            next_year, next_q = (year + 1, 1) if quarter == 4 else (year, quarter + 1)
            quarter_end = date(next_year, next_q * 3 - 2, 1) - timedelta(days=1)
            if quarter_end > max_quarter_end:
                break
            parts.append(f"{year}Q{quarter}")
            year, quarter = next_year, next_q
        return parts

    async def _merge_baostock_shares_locked(
        self, instrument_id: str, batches: dict[str, list[dict[str, str]]]
    ) -> None:
        if not batches:
            return
        existing = self.market.research.stored(instrument_id, "shares", source="baostock")
        prev_rows = list((existing or {}).get("rows") or [])
        prev_parts = set((existing or {}).get("parts") or [])
        seen = {json.dumps(r, separators=(",", ":"), sort_keys=True) for r in prev_rows}
        added: list[dict[str, str]] = []
        new_parts = False
        for part, new_rows in batches.items():
            if part not in prev_parts:
                prev_parts.add(part)
                new_parts = True
            for r in new_rows:
                key = json.dumps(r, separators=(",", ":"), sort_keys=True)
                if key not in seen:
                    seen.add(key)
                    added.append(r)
        if not added and not new_parts:
            return
        combined = sorted(
            [*prev_rows, *added],
            key=lambda r: (r.get("date") or "", json.dumps(r, separators=(",", ":"), sort_keys=True)),
        )
        prev_rev = int((existing or {}).get("revision") or 0)
        updated = {
            **(existing or {}),
            "source": "baostock",
            "pointInTime": True,
            "statutoryLag": False,
            "filingDateMode": "strict",
            "fetchedAt": now_ns(),
            "rows": combined,
            "parts": sorted(prev_parts),
            "revision": prev_rev + (1 if combined != prev_rows else 0) if existing else 1,
        }
        await self.market.research._commit(instrument_id, "shares", updated, source_id="baostock")

    def _schedule_deferred_shares_flush(self, instrument_id: str, part: str, new_rows: list[dict[str, str]]) -> None:
        """Queue shares merge off ``baostock.gate`` to avoid AB-BA deadlock with concurrent ``shares`` jobs."""
        self._pending_shares.setdefault(instrument_id, {})[part] = new_rows
        existing_task = self._share_flush_tasks.get(instrument_id)
        if existing_task is not None and not existing_task.done():
            return

        async def _flush() -> None:
            lock = self.market.research._locks.setdefault((instrument_id, "shares", "baostock"), asyncio.Lock())
            try:
                while True:
                    async with lock:
                        batches = self._pending_shares.pop(instrument_id, None)
                        if not batches:
                            return
                        await self._merge_baostock_shares_locked(instrument_id, batches)
            finally:
                if self._share_flush_tasks.get(instrument_id) is asyncio.current_task():
                    self._share_flush_tasks.pop(instrument_id, None)

        self._share_flush_tasks[instrument_id] = self.market.track_task(asyncio.create_task(_flush()))

    async def _reuse_profit_shares(self, target, part: str, profit_dict: dict[str, str]) -> None:
        """Lock-safely merge ``totalShare`` / ``liqaShare`` from ``query_profit_data`` into BaoStock's shares doc.

        Runs ONLY when BaoStock is the active strict-PIT shares source for this instrument so Tushare
        shares are never overwritten, and defers off ``baostock.gate`` when the shares lock is already
        held by a concurrent ``shares`` fetch (eliminating AB-BA gate/lock deadlock).
        """
        if not profit_dict:
            return
        if self.market.research.source_for(target.instrument, "shares", pit_mode="strict") != "baostock":
            return
        stat_day = parse_date(profit_dict.get("statDate"))
        known_ns = normalize_known_at_ns(profit_dict.get("pubDate"), SH_TZ)
        if stat_day is None or known_ns is None:
            return
        day_str = str(local_day_start_ns(stat_day, SH_TZ))
        known_str = str(known_ns)
        new_rows: list[dict[str, str]] = []
        for field_name, share_kind in (("totalShare", "outstanding"), ("liqaShare", "float")):
            val = parse_float(profit_dict.get(field_name))
            if val is not None and val > 0.0:
                new_rows.append({
                    "date": day_str,
                    "shares": str(int(round(val))),
                    "kind": share_kind,
                    "knownAt": known_str,
                })
        if not new_rows:
            return
        instrument_id = target.instrument["instrumentId"]
        lock = self.market.research._locks.setdefault((instrument_id, "shares", "baostock"), asyncio.Lock())
        if lock.locked():
            self._schedule_deferred_shares_flush(instrument_id, part, new_rows)
            return
        try:
            await asyncio.wait_for(lock.acquire(), timeout=0.05)
        except TimeoutError:
            self._schedule_deferred_shares_flush(instrument_id, part, new_rows)
            return
        try:
            pending = self._pending_shares.pop(instrument_id, {})
            pending[part] = new_rows
            await self._merge_baostock_shares_locked(instrument_id, pending)
        finally:
            lock.release()

    async def research_part(self, source_id: str, target, kind: str, part: str) -> list[dict] | ResearchPayload:
        code = baostock_code(target.code_at())
        if kind == "members":
            query, _ = CN_INDICES[target.code_at()]
            day_text, _, span_text = part.partition(":")
            span_days = int(span_text) if span_text else 7
            _, rows = await self.client.query(query, day_text)
            begin = day_ns(day_text)
            return [{"code": market_code(stock), "from": str(begin), "until": str(begin + span_days * DAY_NS),
                     "knownAt": str(day_ns(updated))} for updated, stock, _name in rows]
        if kind == "st":
            y1_s, _, y2_s = part.partition("..")
            begin_s = f"{y1_s}-01-01"
            end_s = f"{y2_s}-12-31"
            _f, rows = await self.client.query("query_history_k_data_plus", code, "date,isST", begin_s, end_s, "d", "3")
            out = []
            for item in rows:
                if len(item) >= 2 and item[0] and item[1] in ("0", "1"):
                    d_ns = str(day_ns(item[0]))
                    out.append({"date": d_ns, "isST": item[1] == "1", "knownAt": d_ns})
            return out
        year, quarter = part.split("Q")
        if kind == "financials":
            year_i, quarter_i = int(year), int(quarter)
            snapshot: dict[str, dict[str, str]] = {}
            for ep_key, fn_name in _BAOSTOCK_ENDPOINTS:
                fields, rows = await self.client.query(fn_name, code, year_i, quarter_i)
                snapshot[ep_key] = dict(zip(fields, rows[0], strict=True)) if rows and fields else {}
            # Empty/unfiled quarter MUST return [] so parts_sync does NOT mark the quarter done.
            if not any(snapshot.values()):
                return []
            p_end, _q, pub_raw = _snapshot_dates(part, snapshot)
            if p_end is None or normalize_known_at_ns(pub_raw, SH_TZ) is None:
                return []
            await self._reuse_profit_shares(target, part, snapshot.get("profit") or {})
            instrument_id = target.instrument["instrumentId"]
            existing_doc = self.market.research.stored(instrument_id, "financials", source="baostock")
            existing_quarters = dict((existing_doc or {}).get("baostockQuarters") or {})
            existing_quarters[part] = snapshot
            return build_baostock_financials(existing_quarters)
        fields, rows = await self.client.query("query_profit_data", code, int(year), int(quarter))
        out = []
        for item in rows:
            rec = dict(zip(fields, item, strict=True)) if fields and len(fields) == len(item) else {
                "pubDate": item[1] if len(item) > 1 else None,
                "statDate": item[2] if len(item) > 2 else None,
                "totalShare": item[9] if len(item) > 9 else None,
                "liqaShare": item[10] if len(item) > 10 else None,
            }
            stat_day = parse_date(rec.get("statDate"))
            known_ns = normalize_known_at_ns(rec.get("pubDate"), SH_TZ)
            if stat_day is None or known_ns is None:
                continue
            day_str = str(local_day_start_ns(stat_day, SH_TZ))
            known_str = str(known_ns)
            for field_name, share_kind in (("totalShare", "outstanding"), ("liqaShare", "float")):
                val = parse_float(rec.get(field_name))
                if val is not None and val > 0.0:
                    out.append({
                        "date": day_str,
                        "shares": str(int(round(val))),
                        "kind": share_kind,
                        "knownAt": known_str,
                    })
        return out

    async def research_market(self, source_id: str, market: str, kind: str, at: int) -> list[dict]:
        """The whole market's CSRC industry at a date, in one query; rows carry their code."""
        if kind != "classification" or market != "CN":
            raise MarketError("unsupported", t("Baostock has no market-wide {kind} for {market}", kind=kind, market=market), source_id=source_id)
        _f, rows = await self.client.query("query_stock_industry", "", _date_text(at))
        return [{"stock": stock, **value} for stock, value in map(_industry_row, rows)]


def _industry_row(item: list[str]) -> tuple[str, dict]:
    updated, bcode, _name, industry, scheme = item[:5]
    code = name = None
    if industry:
        split = next((i for i, ch in enumerate(industry) if not (ch.isascii() and ch.isalnum())), len(industry))
        code, name = industry[:split] or None, industry[split:] or industry
    known = str(day_ns(updated)) if updated else str(now_ns())
    return market_code(bcode), {"scheme": "csrc" if scheme == "证监会行业分类" else scheme, "level": "industry",
                                "code": code, "name": name, "from": None, "until": None, "knownAt": known}


def _number(text: str | None) -> float:
    try:
        return float(text) if text else 0.0
    except ValueError:
        return 0.0


def _text(value: float) -> str:
    return np.format_float_positional(round(value, 10), trim="-")


def _day_text(text: str | None) -> str | None:
    return str(day_ns(text)) if text else None


# ── Pure BaoStock 5-Endpoint Quarterly Financial Normalizer ──────────────────


def _baostock_raw_unit(col: str) -> tuple[str, str | None]:
    if col in ("totalShare", "liqaShare"):
        return "shares", None
    if col == "epsTTM":
        return "CNY/shares", None
    if col in ("netProfit", "MBRevenue"):
        return "CNY", "CNY"
    return "ratio", None


def _snapshot_dates(part: str, snap: dict[str, dict[str, Any]]) -> tuple[date | None, int | None, Any]:
    stat_raw: Any = None
    pub_raw: Any = None
    for ep_key in ("profit", "balance", "cashflow", "dupont", "growth"):
        ep = snap.get(ep_key) or {}
        if not stat_raw and ep.get("statDate"):
            stat_raw = ep.get("statDate")
        if not pub_raw and ep.get("pubDate"):
            pub_raw = ep.get("pubDate")
    p_end = parse_date(stat_raw)
    quarter = _QUARTER_BY_MONTH.get(p_end.month) if p_end is not None else None
    if quarter is None and "Q" in part:
        _, _, q_text = part.partition("Q")
        if q_text in ("1", "2", "3", "4"):
            quarter = int(q_text)
    return p_end, quarter, pub_raw


def build_baostock_financials(quarters: dict[str, dict[str, dict[str, Any]]]) -> ResearchPayload:
    """Recompute complete BaoStock PIT financials from accumulated quarterly 5-endpoint snapshots.

    Applies all live-measured bug fixes:
    - Never uses ``liabilityToAsset`` (broken 100x scale flip from 2024Q2); computes
      ``debt_to_assets = 1 - 1 / assetToEquity`` and ``debt_to_equity = assetToEquity - 1``
      only when ``assetToEquity >= 1.0``.
    - Strictly computes parent net profit as ``netProfit * dupontPnitoni`` (omitted if missing).
    - Revenue prefers ``MBRevenue > 0`` with guarded fallback ``netProfit / npMargin`` only when
      ``abs(npMargin) >= 1e-4`` and ``netProfit * npMargin > 0``.
    - Converts YTD ``gross_profit = revenue_ytd * gpMargin``, ``net_income``, ``revenue``, and
      ``ocf = netProfit * CFOToNP`` through ``derive_ytd_series`` before computing TTM margins
      and single-quarter YoY growth.
    - Emits ``roe_ttm`` ONLY on Q4 annual filings (``profit.roeAvg``; Q1-Q3 omitted).
    - Normalizes ``pubDate`` to ``Asia/Shanghai`` EOD ``23:59:59.999999999`` and tracks missing
      ``pubDate`` rows in ``MissingKnownAtTracker``.
    """
    missing_known = MissingKnownAtTracker()

    rev_ytd_pts: list[YtdPoint] = []
    gp_ytd_pts: list[YtdPoint] = []
    ni_ytd_pts: list[YtdPoint] = []
    ocf_ytd_pts: list[YtdPoint] = []
    eps_ttm_pts: list[DerivedPoint] = []
    roe_ttm_pts: list[DerivedPoint] = []
    debt_to_assets_pts: list[DerivedPoint] = []
    debt_to_equity_pts: list[DerivedPoint] = []
    current_ratio_pts: list[DerivedPoint] = []

    raw_rows: list[dict[str, Any]] = []
    seen_periods: dict[date, tuple[int, int, dict[str, dict[str, Any]]]] = {}

    for part in sorted(quarters):
        snap = quarters.get(part) or {}
        if not any(snap.get(k) for k, _ in _BAOSTOCK_ENDPOINTS):
            continue
        p_end, quarter, pub_raw = _snapshot_dates(part, snap)
        if p_end is None or quarter not in (1, 2, 3, 4):
            continue
        known_at = normalize_known_at_ns(pub_raw, SH_TZ)
        if known_at is None:
            missing_known.record(f"baostock:{part}@{p_end.isoformat()}")
            continue
        prev = seen_periods.get(p_end)
        if prev is None or known_at >= prev[1]:
            seen_periods[p_end] = (quarter, known_at, snap)

    for p_end in sorted(seen_periods):
        quarter, known_at, snap = seen_periods[p_end]
        profit = snap.get("profit") or {}
        balance = snap.get("balance") or {}
        cashflow = snap.get("cashflow") or {}
        dupont = snap.get("dupont") or {}

        net_profit = parse_float(profit.get("netProfit"))
        np_margin = parse_float(profit.get("npMargin"))
        gp_margin = parse_float(profit.get("gpMargin"))
        mb_rev = parse_float(profit.get("MBRevenue"))
        eps_ttm_val = parse_float(profit.get("epsTTM"))
        roe_avg = parse_float(profit.get("roeAvg"))
        pnitoni = parse_float(dupont.get("dupontPnitoni"))
        cfo_to_np = parse_float(cashflow.get("CFOToNP"))

        # 1. Revenue YTD: prefer MBRevenue > 0; fallback netProfit / npMargin only when numerically safe.
        rev_ytd: float | None = None
        if mb_rev is not None and mb_rev > 0.0:
            rev_ytd = mb_rev
        elif (
            net_profit is not None
            and np_margin is not None
            and abs(np_margin) >= 1e-4
            and (net_profit * np_margin) > 0.0
        ):
            implied_rev = net_profit / np_margin
            if math.isfinite(implied_rev) and implied_rev > 0.0:
                rev_ytd = implied_rev
        if rev_ytd is not None:
            rev_ytd_pts.append(YtdPoint(p_end, quarter, rev_ytd, known_at, "CNY", "CNY", 0))
            if gp_margin is not None:
                gp_ytd_pts.append(YtdPoint(p_end, quarter, rev_ytd * gp_margin, known_at, "CNY", "CNY", 0))

        # 2. Parent net income YTD strictly via netProfit * dupontPnitoni (never mix minority-inclusive netProfit).
        if net_profit is not None and pnitoni is not None:
            ni_ytd_pts.append(YtdPoint(p_end, quarter, net_profit * pnitoni, known_at, "CNY", "CNY", 0))

        # 3. Operating cash flow YTD via netProfit * CFOToNP.
        if net_profit is not None and cfo_to_np is not None:
            ocf_ytd_pts.append(YtdPoint(p_end, quarter, net_profit * cfo_to_np, known_at, "CNY", "CNY", 0))

        # 4. EPS TTM (reported on report-date share basis).
        if eps_ttm_val is not None:
            eps_ttm_pts.append(DerivedPoint(p_end, "TTM", eps_ttm_val, known_at, "CNY", "CNY/shares", 0))

        # 5. ROE TTM: ONLY Q4 annual profit.roeAvg (Q1-Q3 honestly omitted).
        if quarter == 4 and roe_avg is not None:
            roe_ttm_pts.append(DerivedPoint(p_end, "TTM", roe_avg, known_at, None, "ratio", 0))

        # 6. Solvency ratios: NEVER use liabilityToAsset (100x bug since 2024Q2); require assetToEquity >= 1.0.
        ate = parse_float(balance.get("assetToEquity"))
        if ate is None:
            ate = parse_float(dupont.get("dupontAssetStoEquity"))
        if ate is not None and ate >= 1.0:
            debt_to_assets_pts.append(DerivedPoint(p_end, "MRQ", 1.0 - 1.0 / ate, known_at, None, "ratio", 0))
            debt_to_equity_pts.append(DerivedPoint(p_end, "MRQ", ate - 1.0, known_at, None, "ratio", 0))

        cur_ratio = parse_float(balance.get("currentRatio"))
        if cur_ratio is not None and cur_ratio > 0.0:
            current_ratio_pts.append(DerivedPoint(p_end, "MRQ", cur_ratio, known_at, None, "ratio", 0))

        # 7. Raw numeric endpoint rows (scope="raw", raw:baostock:<endpoint>:<field>).
        p_end_ns = str(local_day_start_ns(p_end, SH_TZ))
        known_str = str(known_at)
        for ep_key, _fn_name in _BAOSTOCK_ENDPOINTS:
            ep_data = snap.get(ep_key) or {}
            p_kind = "MRQ" if ep_key == "balance" else ("FY" if quarter == 4 else ("FQ" if quarter == 1 else "YTD"))
            for col in sorted(ep_data):
                if col in _BAOSTOCK_META_COLS:
                    continue
                val = parse_float(ep_data.get(col))
                if val is None:
                    continue
                raw_unit, raw_ccy = _baostock_raw_unit(col)
                raw_rows.append({
                    "metric": f"raw:baostock:{ep_key}:{col}",
                    "periodEnd": p_end_ns,
                    "periodKind": p_kind,
                    "value": format_metric_value(val),
                    "unit": raw_unit,
                    "currency": raw_ccy,
                    "knownAt": known_str,
                    "revision": 0,
                    "scope": "raw",
                })

    # Derive FQ / TTM series through shared YTD engine.
    revenue_fq, revenue_ttm = derive_ytd_series(rev_ytd_pts, include_fq=True, include_ttm=True)
    _, gross_profit_ttm = derive_ytd_series(gp_ytd_pts, include_fq=False, include_ttm=True)
    net_income_fq, net_income_ttm = derive_ytd_series(ni_ytd_pts, include_fq=True, include_ttm=True)
    _, ocf_ttm = derive_ytd_series(ocf_ytd_pts, include_fq=False, include_ttm=True)

    # TTM margins from derived TTM totals (NEVER pass YTD gpMargin / npMargin directly as TTM).
    ratios = compute_standard_ratios(
        revenue_ttm=revenue_ttm,
        gross_profit_ttm=gross_profit_ttm,
        net_income_ttm=net_income_ttm,
    )

    # True single-quarter YoY growth from derived FQ.
    revenue_yoy = compute_yoy_series(revenue_fq, period_kind="FQ", require_positive_prior=True)
    net_income_yoy = compute_yoy_series(net_income_fq, period_kind="FQ", require_positive_prior=True)

    raw_standard_series: dict[str, list[DerivedPoint]] = {
        "revenue_ttm": revenue_ttm,
        "revenue_q": revenue_fq,
        "gross_profit_ttm": gross_profit_ttm,
        "net_income_ttm": net_income_ttm,
        "net_income_q": net_income_fq,
        "eps_ttm": eps_ttm_pts,
        "ocf_ttm": ocf_ttm,
        "revenue_yoy": revenue_yoy,
        "net_income_yoy": net_income_yoy,
        "roe_ttm": roe_ttm_pts,
        "gross_margin_ttm": ratios["gross_margin_ttm"],
        "net_margin_ttm": ratios["net_margin_ttm"],
        "debt_to_assets": debt_to_assets_pts,
        "debt_to_equity": debt_to_equity_pts,
        "current_ratio": current_ratio_pts,
    }

    standard_series: dict[str, list[DerivedPoint]] = {}
    for metric_name, pts in raw_standard_series.items():
        deduped: list[DerivedPoint] = []
        by_end: dict[date, list[DerivedPoint]] = defaultdict(list)
        for pt in pts:
            by_end[pt.period_end].append(pt)
        for p_end in sorted(by_end):
            kept: list[DerivedPoint] = []
            for pt in sorted(by_end[p_end], key=lambda p: (p.known_at, p.revision)):
                if not kept:
                    kept.append(pt)
                elif not values_close(pt.value, kept[-1].value):
                    kept.append(
                        DerivedPoint(
                            pt.period_end,
                            pt.period_kind,
                            pt.value,
                            pt.known_at,
                            pt.currency,
                            pt.unit,
                            kept[-1].revision + 1,
                        )
                    )
            deduped.extend(kept)
        standard_series[metric_name] = deduped

    return pack_financials_payload(
        standard_series,
        raw_rows,
        SH_TZ,
        meta={
            "pointInTime": True,
            "statutoryLag": False,
            "filingDateMode": "strict",
            "reportingCadence": "quarterly",
            "functionalCurrency": "CNY",
            "adrGuard": False,
            "droppedMissingKnownAt": missing_known.to_dict(),
            "baostockQuarters": quarters,
        },
        replace_rows=True,
    )
