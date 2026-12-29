"""Binance public data files (data.binance.vision) and where a reused code changed hands.

The files are Binance's own archive: spot and futures K lines (last, mark, index,
premium), funding rates by month, and per-day ``metrics`` (open interest, long/short
ratios, taker volume every 5 minutes), including contracts the API no longer lists.
A month's file appears in the first days of the next month, a day's file 07:00–09:00
UTC the next day. They are declared as archives (``rows``); Market's planner asks one
file at a time, falls to the day files and the API where one is missing (monthly files
sometimes miss days the day files have) and to the files where the API no longer
serves a delisted futures contract.

Codes are reused (spot LUNAUSDT is old LUNA until 2022-05-13 and new LUNA from
2022-05-31). Market splits a code where the contract changed:

- futures: at ``onboardDate`` when the 7 days before it had no real trade (zero-trade
  filler rows or no rows); without ``onboardDate``, where real trading resumes after at
  least 7 quiet days. Filler rows (no volume, no trades, open = high = low = close) are
  never prices: the source has none there.
- spot: at a gap of at least 7 days across which the price moved 1,000-fold or more;
  a gap with matching prices is the same pair trading again (the gap has none).

The older part belongs to a retired contract (``retiredAt`` = the day of its last real
trade, frozen in the identity store); the current contract starts at the cut.
"""

from __future__ import annotations

import array
import asyncio
import csv
import gzip
import io
import math
import re
import zipfile
import zlib
from datetime import UTC, datetime

import numpy as np
from talyx_sdk.i18n import t

from vocabulary.identity import timeframe_nanoseconds

from .. import bars
from ..common import DAY_NS, NS, MarketError, now_ns
from ..routing import in_worker
from . import _archive_io, _recent_1s, tick_agg
from .base import History, archive, empty_history, row

FILES = "https://data.binance.vision/data"
LISTING = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision"
SPOT_API = "https://data-api.binance.vision/api/v3"
KLINES = {"last": "klines", "mark": "markPriceKlines", "index": "indexPriceKlines", "premium": "premiumIndexKlines"}
METRICS = {"open_interest": ("sum_open_interest", "sum_open_interest_value"),
           "top_trader_account_ratio": ("count_toptrader_long_short_ratio",),
           "top_trader_position_ratio": ("sum_toptrader_long_short_ratio",),
           "long_short_account_ratio": ("count_long_short_ratio",),
           "taker_volume": ("sum_taker_long_short_vol_ratio",)}
QUIET_NS = 7 * DAY_NS
SPOT_JUMP = 1000.0
SPOT_FILES = "2017-08-01"
FUTURES_START = "2019-09-01"
# Futures K lines older than a month come from the files: they keep delisted contracts and the zero-trade filler rows
# a reused code is cut by, and the API only the current contract.
FUTURES_API = "P30D"
RATIOS = ("long_short_account_ratio", "top_trader_account_ratio", "top_trader_position_ratio", "taker_volume")
SPOT_HISTORY_START_MS = 1_500_000_000_000  # 2017-07-14, before Binance's first pair
MS = 1_000_000


def family(record: dict) -> str:
    if record["marketType"] == "spot":
        return "spot"
    return "futures/cm" if record.get("contractOrientation") == "inverse" else "futures/um"


def _month_label(moment: int) -> str:
    return datetime.fromtimestamp(moment // NS, UTC).strftime("%Y-%m")


def _day_label(moment: int) -> str:
    return datetime.fromtimestamp(moment // NS, UTC).strftime("%Y-%m-%d")


def _unzip_csv(body: bytes) -> list[list[str]]:
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        name = next(n for n in archive.namelist() if n.endswith(".csv"))
        with archive.open(name) as raw_fp:
            rows = [
                row
                for row in csv.reader(io.TextIOWrapper(raw_fp, encoding="utf-8", errors="replace", newline=""))
                if row
            ]
    if rows and not rows[0][0].strip().lstrip("-").replace(".", "", 1).isdigit() and ":" not in rows[0][0]:
        rows = rows[1:]  # header (futures files carry one since 2022)
    return rows


def _instant(value: str) -> int:
    """File timestamps: milliseconds, microseconds (spot from 2025) or 'YYYY-MM-DD HH:MM:SS' (metrics)."""
    value = value.strip()
    if ":" in value:
        return int(datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC).timestamp()) * NS
    number = int(float(value))
    return number * 1000 if number > 10**14 else number * MS


def kline_columns(rows: list[list[str]], step: int, volume_column: int = 5) -> bars.Columns:
    if not rows:
        return {**bars.empty(), "trades": np.empty(0, dtype=np.float64)}
    times = np.asarray([_instant(row[0]) for row in rows], dtype=np.int64)
    array = np.asarray([[float(row[i]) for i in (1, 2, 3, 4, volume_column)] for row in rows], dtype=np.float64)
    trades = np.asarray([float(row[8]) if len(row) > 8 and row[8] != "" else np.nan for row in rows],
                        dtype=np.float64)
    cols: bars.Columns = {
        "time": times, "close_time": times + step, "open": array[:, 0], "high": array[:, 1],
        "low": array[:, 2], "close": array[:, 3], "volume": array[:, 4], "trades": trades,
    }
    if volume_column == 5:
        turnover = np.asarray([float(row[7]) if len(row) > 7 and row[7] != "" else np.nan for row in rows],
                              dtype=np.float64)
        if not np.isnan(turnover).all():
            cols["turnover"] = turnover
        buy_vol = np.asarray([float(row[9]) if len(row) > 9 and row[9] != "" else np.nan for row in rows],
                             dtype=np.float64)
        if not np.isnan(buy_vol).all():
            cols["buyVolume"] = buy_vol
            cols["sellVolume"] = np.where(
                np.isnan(buy_vol) | np.isnan(array[:, 4]), np.nan, np.maximum(0.0, array[:, 4] - buy_vol)
            )
    else:
        buy_vol = np.asarray([float(row[10]) if len(row) > 10 and row[10] != "" else np.nan for row in rows],
                             dtype=np.float64)
        if not np.isnan(buy_vol).all():
            cols["buyVolume"] = buy_vol
            cols["sellVolume"] = np.where(
                np.isnan(buy_vol) | np.isnan(array[:, 4]), np.nan, np.maximum(0.0, array[:, 4] - buy_vol)
            )
    return bars.sort_unique(cols)


def filler(columns: bars.Columns) -> np.ndarray:
    """Rows a futures file carries after a contract stopped trading: no volume, no trades, a flat price."""
    if not bars.length(columns):
        return np.zeros(0, dtype=bool)
    flat = (columns["open"] == columns["high"]) & (columns["high"] == columns["low"]) & \
        (columns["low"] == columns["close"])
    quiet = (columns["volume"] == 0) & ((columns["trades"] == 0) | np.isnan(columns["trades"]))
    return flat & quiet


def spans_of(times: np.ndarray, step: int) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for moment in map(int, times):
        if out and out[-1][1] == moment:
            out[-1] = (out[-1][0], moment + step)
        else:
            out.append((moment, moment + step))
    return out


def find_cuts(daily: bars.Columns, *, spot: bool, onboard: int | None) -> dict:
    """Cuts and source-has-none spans from a code's daily bars (see the module docstring)."""
    real = bars.take(daily, ~filler(daily)) if bars.length(daily) else daily
    times = real["time"] if bars.length(real) else np.zeros(0, dtype=np.int64)
    cuts: list[dict] = []
    none: list[tuple[int, int]] = []
    if spot:
        for index in range(1, len(times)):
            before, after = int(times[index - 1]), int(times[index])
            if after - before <= DAY_NS:
                continue
            none.append((before + DAY_NS, after))
            previous, following = float(real["close"][index - 1]), float(real["open"][index])
            if after - before - DAY_NS >= QUIET_NS and previous > 0 and following > 0 and \
                    max(previous / following, following / previous) >= SPOT_JUMP:
                cuts.append({"retiredAt": str(before), "cut": str(after)})
    elif onboard is not None:
        earlier = times[times < onboard]
        if len(earlier) and onboard - (int(earlier[-1]) + DAY_NS) >= QUIET_NS:
            cuts.append({"retiredAt": str(int(earlier[-1])), "cut": str(onboard)})
    else:
        for index in range(1, len(times)):
            before, after = int(times[index - 1]), int(times[index])
            if after - before - DAY_NS >= QUIET_NS:
                cuts.append({"retiredAt": str(before), "cut": str(after)})
    return {"cuts": cuts, "none": [[str(a), str(b)] for a, b in none],
            "onboard": None if onboard is None else str(onboard), "scannedAt": str(now_ns())}


def bounds(segments: dict, retired_at: str | None) -> tuple[int | None, int | None]:
    """[lower, upper) of one contract on a reused code; None = open."""
    cuts = segments.get("cuts") or []
    if retired_at is None:
        return (int(cuts[-1]["cut"]) if cuts else None), None
    for index, cut in enumerate(cuts):
        if cut["retiredAt"] == str(retired_at):
            lower = int(cuts[index - 1]["cut"]) if index else None
            return lower, int(cut["retiredAt"]) + DAY_NS
    return None, int(retired_at) + DAY_NS


class BinanceFiles:
    def __init__(self, source):
        self.source = source
        self.market = source.market
        self.egress = source.egress
        self._segments: dict[tuple[str, str], dict] = {}
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._listings: dict[str, list[str]] = {}

    # ── files ───────────────────────────────────────────────────────────────

    async def rows(self, url: str) -> list[list[str]] | None:
        status, body, _headers = await self.egress.request("binance", url, accept_status=(404,), timeout=60)
        if status == 404:
            return None
        try:
            return await in_worker(_unzip_csv, body)
        except (zipfile.BadZipFile, zlib.error, OSError, EOFError, StopIteration, ValueError) as exc:
            raise MarketError("source_unavailable", t("binance file {value} is unreadable: {exc}", value=url.rsplit('/', 1)[-1], exc=exc),
                              source_id="binance") from exc

    async def listing(self, prefix: str) -> list[str]:
        """Names under an S3 prefix (sub-prefixes and files), following pages; retries 503 Slow Down."""
        if prefix in self._listings:
            return self._listings[prefix]
        names, marker = [], None
        while True:
            params = {"delimiter": "/", "prefix": prefix}
            if marker:
                params["marker"] = marker
            for attempt in range(5):
                status, body, _headers = await self.egress.request("binance", LISTING, params=params,
                                                                   accept_status=(503,), timeout=60)
                if status != 503:
                    break
                await asyncio.sleep(1.5 * (attempt + 1))
            else:
                raise MarketError("rate_limited", t("binance file listing answers 503 Slow Down"), source_id="binance",
                                  status=503, retry_at=now_ns() + 60 * NS)
            text = body.decode("utf-8", "replace")
            found = re.findall(r"<Prefix>([^<]+)</Prefix>", text)[1:] + re.findall(r"<Key>([^<]+)</Key>", text)
            names += [name[len(prefix):].rstrip("/") for name in found if name.startswith(prefix)]
            truncated = "<IsTruncated>true</IsTruncated>" in text
            following = re.search(r"<NextMarker>([^<]+)</NextMarker>", text)
            if not truncated:
                break
            marker = following.group(1) if following else (prefix + names[-1] + ("/" if found[-1].endswith("/")
                                                                                   else ""))
        self._listings[prefix] = names
        return names

    # ── answers ─────────────────────────────────────────────────────────────

    def declare(self, scope: dict, periods: list[tuple]) -> list[dict]:
        """Binance's history rows: spot and futures K lines, funding, open interest and the ratios, with its files."""
        def files(start: str, bases=("last",)) -> dict:
            return {"archives": [archive("month", start, "P3D", bases=bases), archive("day", start, "PT12H",
                                                                                      bases=bases)]}
        def trade_files(start: str) -> dict:
            return {"archives": [archive("month", start, "P3D"), archive("day", start, "PT12H")]}
        spot = {**scope, "marketTypes": ["spot"]}
        swap = {**scope, "marketTypes": ["swap"]}
        option = {**scope, "marketTypes": ["option"]}
        metrics = {"archives": [archive("day", "2021-12-01", "PT12H")]}
        spot_1s = {
            "archives": [archive("day", SPOT_FILES, "PT12H")],
            "downloadBytesPerDay": 2_600_000,
            "diskBytesPerDay": 2_000_000,
        }
        futures_1s = {
            "archives": [archive("day", FUTURES_START, "PT12H")],
            "synthesizedFrom": "trades",
            "downloadBytesPerDay": 45_000_000,
            "diskBytesPerDay": 2_000_000,
        }
        return [
            row(spot, "bars", [(tf, depth, rows_, files(SPOT_FILES)) for tf, depth, rows_, _more in periods],
                live="realtime", delisted=True, live_periods=["1m"], price_bases=["last"]),
            row(spot, "bars", [("1s", "P1D", 1000, spot_1s)],
                live="realtime", delisted=True, live_periods=["1s"], price_bases=["last"]),
            row({**scope, "marketTypes": ["swap", "future"]}, "bars",
                [(tf, FUTURES_API, rows_, files(FUTURES_START, tuple(KLINES))) for tf, _depth, rows_, _more in periods],
                live="realtime", delisted=True, live_periods=["1m"], price_bases=list(KLINES)),
            row({**scope, "marketTypes": ["swap", "future"]}, "bars", [("1s", "P2D", 86_400, futures_1s)],
                live="realtime", delisted=True, live_periods=["1s"], price_bases=["last"]),
            row(option, "bars", periods, live="realtime", live_periods=["1m"], price_bases=["last"]),
            row(spot, "trades", [("1m", "P1D", 1000, trade_files(SPOT_FILES))], live="realtime", delisted=True),
            row({**scope, "marketTypes": ["swap", "future"]}, "trades",
                [("1m", "P1D", 1000, trade_files(FUTURES_START))], live="realtime", delisted=True),
            row(option, "trades", [("1m", "P1D", 1000)], live="realtime"),
            row(swap, "funding_rate",
                [("8h", "P90D", 100, {"archives": [archive("month", "2020-01-01", "P3D")]})],
                live="realtime", delisted=True),
            row(
                swap,
                "open_interest",
                [
                    ("5m", "P30D", 500, metrics),
                    ("15m", "P29D", 500),
                    ("30m", "P29D", 500),
                    ("1h", "P29D", 500),
                    ("2h", "P29D", 500),
                    ("4h", "P29D", 500),
                    ("6h", "P29D", 500),
                    ("12h", "P29D", 500),
                    ("1d", "P29D", 500),
                ],
                live="realtime",
                delisted=True,
            ),
            *[row(swap, kind, [("5m", "P30D", 500, metrics)], delisted=True) for kind in RATIOS]]

    async def history(self, target, kind: str, timeframe: str | None, basis: str, start: int, end: int,
                      file: tuple[str, int] | None) -> History:
        """One answer for a contract, from one of its files or from the API; a reused code answers only for the
        contract's own segment (see the module docstring)."""
        record = target.instrument
        fam = family(record)
        native = record.get("nativeId") or record["symbol"].split(":")[0].replace("/", "")
        onboard = None
        if fam != "spot" and record.get("retiredAt") is None:
            try:
                info = ((await self.source.markets("binance")).get(record["symbol"]) or {}).get("info") or {}
            except MarketError:
                if file is None:
                    raise
                info = {}
            if info.get("onboardDate"):
                onboard = int(info["onboardDate"]) * MS
        if fam != "spot" and record.get("retiredAt") is None and onboard is not None and start >= onboard and (
            file is None or kind != "bars"
        ):
            segments = {"cuts": [{"retiredAt": "", "cut": str(onboard)}], "none": []}
        else:
            segments = await self.segments(record, onboard)
        lower, upper = bounds(segments, record.get("retiredAt"))
        if (upper is not None and start >= upper) or (lower is not None and end <= lower):
            return empty_history("source_has_none")
        if lower is not None and start < lower:
            return History(bars.empty(), lower, none=[(start, lower)])
        if file is not None:
            env_kw = {"environment": target.environment} if target.environment != "production" else {}
            return await self._file(
                fam, native, kind, timeframe, basis, file, start, end, lower, upper,
                record=record, **env_kw,
            )
        if record.get("active") is False and record.get("retiredAt") is None and fam != "spot":
            return History(bars.empty(), missing=True)  # a delisted futures contract: only its files have it
        if kind == "bars" and timeframe == "1s" and fam != "spot":
            return await self._futures_1s_rest_warmup(target, record, basis, start, end, upper)
        history = await self.source._rest_history("binance", target, kind, timeframe, basis, start, end)
        stop = history.next if history.next is not None else end
        if upper is not None and stop > upper:
            history.columns = bars.window(history.columns, None, upper) if bars.length(history.columns) \
                else history.columns
            history.none.append((max(upper, start), stop))
        for a, b in segments.get("none", []):
            a, b = int(a), int(b)
            if b > start and a < stop:
                history.none.append((max(a, start), min(b, stop)))
        return history

    async def _futures_1s_rest_warmup(
        self, target, record: dict, basis: str, start: int, end: int, upper: int | None
    ) -> History:
        """Synthesize contiguous 1s futures bars via backward ``aggTrades`` pagination (no forward fallback holes)."""
        del record
        now = now_ns()
        eff_end = min(end, upper, now) if upper is not None else min(end, now)
        is_live_tail = eff_end >= now - 5 * NS
        return await _recent_1s.synthesize_recent_1s(
            source_id="binance",
            market=self.market,
            target=target,
            basis=basis,
            start=start,
            end=end,
            upper=upper,
            fetch_trades=lambda req_start, stop: self.source._binance_trades_history(
                target,
                req_start,
                stop,
                max_pages=6 if is_live_tail else 16,
                budget_s=2.0 if is_live_tail else 4.5,
                backward=True,
            ),
            continuous=True,
        )

    async def _stream_to_temp_and_parse(self, url: str, parser, *args, **kwargs):
        """Download ``url`` via shared streaming spooled temp helper and parse in worker."""
        root = getattr(self.market, "root", None)
        async with _archive_io.stream_url_to_spooled_file(self.egress, "binance", url, root=root) as handle:
            if handle is None:
                return None
            try:
                return await in_worker(parser, handle, *args, **kwargs)
            except (zipfile.BadZipFile, gzip.BadGzipFile, zlib.error, OSError, EOFError, StopIteration, ValueError) as exc:
                raise MarketError(
                    "source_unavailable",
                    t("binance file {value} is unreadable: {exc}", value=url.rsplit("/", 1)[-1], exc=exc),
                    source_id="binance",
                ) from exc

    async def _file(self, fam: str, native: str, kind: str, timeframe: str | None, basis: str,
                    file: tuple[str, int], start: int, end: int, lower: int | None, upper: int | None,
                    *, record: dict | None = None, environment: str = "production") -> History:
        unit, first = file
        label = _month_label(first) if unit == "month" else _day_label(first)
        folder = f"{FILES}/{fam}/{'monthly' if unit == 'month' else 'daily'}"
        if kind == "trades":
            url = f"{folder}/aggTrades/{native}/{native}-aggTrades-{label}.zip"
            hi = min(end, upper) if upper is not None else end
            cols = await self._stream_to_temp_and_parse(
                url, _parse_binance_agg_trades_file, start=start, end=hi, instrument=record
            )
            if cols is None:
                return History({}, missing=True)
            none_spans = [(max(upper, start), end)] if upper is not None and end > upper else []
            if not len(cols["time"]):
                return History({}, none=none_spans, empty_reason="source_has_none")
            return History(cols, none=none_spans)
        if kind == "bars" and timeframe == "1s":
            if basis != "last":
                raise MarketError("unsupported", t("Binance 1s bars only support last price"), source_id="binance")
            hi = min(end, upper) if upper is not None else end
            none_spans = [(max(upper, start), end)] if upper is not None and end > upper else []
            if fam == "spot":
                url = f"{folder}/klines/{native}/1s/{native}-1s-{label}.zip"
                columns = await self._stream_to_temp_and_parse(
                    url, _stream_kline_zip, NS, 5, start=start, end=hi
                )
                if columns is None:
                    return History(bars.empty(), missing=True)
                columns.pop("trades", None)
                return History(columns if bars.length(columns) else bars.empty(), none=none_spans)
            # Binance UM/CM perpetuals & futures have no native 1s klines (404): synthesize from aggTrades and discard.
            local_tr = await in_worker(
                tick_agg.local_day_trades, self.market, record, start, hi, environment=environment
            )
            if local_tr is not None:
                columns = await in_worker(tick_agg.aggregate_trades_columns, local_tr, NS, start=start, end=hi)
                return History(columns if bars.length(columns) else bars.empty(), none=none_spans)
            url = f"{folder}/aggTrades/{native}/{native}-aggTrades-{label}.zip"
            columns = await self._stream_to_temp_and_parse(
                url, _stream_binance_agg_trades_to_bars, NS, start=start, end=hi, instrument=record
            )
            if columns is None:
                return History(bars.empty(), missing=True)
            return History(columns if bars.length(columns) else bars.empty(), none=none_spans)
        if kind == "bars":
            rows = await self.rows(f"{folder}/{KLINES[basis]}/{native}/{timeframe}/{native}-{timeframe}-{label}.zip")
        elif kind == "funding_rate":
            rows = await self.rows(f"{folder}/fundingRate/{native}/{native}-fundingRate-{label}.zip")
        else:
            rows = await self.rows(f"{folder}/metrics/{native}/{native}-metrics-{label}.zip")
        if rows is None:
            return History(bars.empty(), missing=True)
        if kind == "funding_rate":
            # calc_time is the funding moment, sometimes a few milliseconds late: whole seconds.
            times = np.asarray([_instant(row[0]) // NS * NS for row in rows], dtype=np.int64)
            columns = bars.sort_unique({"time": times, "intervalHours": np.asarray([float(row[1]) for row in rows]),
                                        "rate": np.asarray([float(row[2]) for row in rows])})
            return History(bars.window(columns, start, end))
        if kind != "bars":
            is_inverse = fam == "futures/cm"
            csize = float((record or {}).get("contractSize") or 1.0)
            return History(bars.window(_metric_columns(rows, kind, inverse=is_inverse, contract_size=csize), start, end))
        step = timeframe_nanoseconds(timeframe)
        # A month of minutes is 44,640 rows of text: read in a worker thread, not on the event loop.
        columns = bars.window(await in_worker(kline_columns, rows, step, 7 if fam == "futures/cm" and basis == "last" else 5), start, end)
        none: list[tuple[int, int]] = []
        # Only last-price futures klines carry zero-trade retired filler rows; mark/index/premium always have volume==0.
        if fam != "spot" and basis == "last" and bars.length(columns):
            flat = filler(columns)
            none += spans_of(columns["time"][flat], step)
            columns = bars.take(columns, ~flat)
        if upper is not None and end > upper:
            none.append((max(upper, start), end))
            columns = bars.window(columns, None, upper)
        columns.pop("trades", None)
        if basis != "last":
            columns.pop("turnover", None)
            columns.pop("buyVolume", None)
            columns.pop("sellVolume", None)
        return History(columns if bars.length(columns) else bars.empty(), none=none)

    # ── reused codes ────────────────────────────────────────────────────────

    async def segments(self, record: dict, onboard: int | None) -> dict:
        fam = family(record)
        native = record.get("nativeId") or record["symbol"].split(":")[0].replace("/", "")
        key = (fam, native)
        cached = self._segments.get(key)
        if cached is None:
            cached = await in_worker(self.market.identity.segments, "binance", fam, native)
        stale = cached is not None and onboard is not None and (cached.get("onboard") is None
                                                                 or int(cached["onboard"]) < onboard)
        if cached is not None and not stale:
            self._segments[key] = cached
            return cached
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            if key in self._segments and not stale:
                return self._segments[key]
            if fam == "spot":
                daily = await self._spot_daily(native)
                value = find_cuts(daily, spot=True, onboard=None)
            else:
                daily = await self._futures_daily(fam, native, onboard)
                value = find_cuts(daily, spot=False, onboard=onboard)
            if cached is not None:
                # A cut once made stays: a later scan only adds cuts.
                known = {cut["retiredAt"] for cut in cached.get("cuts", [])}
                value["cuts"] = cached.get("cuts", []) + [c for c in value["cuts"] if c["retiredAt"] not in known]
            retired = []
            current = record if record.get("retiredAt") is None else None
            if current is not None:
                for cut in value["cuts"]:
                    retired.append({**{k: v for k, v in current.items() if k != "instrumentId"},
                                    "retiredAt": cut["retiredAt"], "active": False})
            await in_worker(self.market.identity.save_segments, "binance", fam, native, value,
                            current["instrumentId"] if current else None, retired)
            self._segments[key] = value
            return value

    async def _spot_daily(self, native: str) -> bars.Columns:
        """Every daily bar of a spot pair: the 1,000-day pages are asked at once (one round trip)."""
        page_ms = 1000 * 86_400_000
        starts = range(SPOT_HISTORY_START_MS, now_ns() // MS + 86_400_000, page_ms)
        pages = await asyncio.gather(*(self.egress.json("binance", f"{SPOT_API}/klines",
                                                        params={"symbol": native, "interval": "1d",
                                                                "startTime": since, "endTime": since + page_ms - 1,
                                                                "limit": 1000}, timeout=30)
                                       for since in starts))
        rows = [item for page in pages for item in page]
        return kline_columns([[str(item[0]), *item[1:]] for item in rows], DAY_NS)

    async def _futures_daily(self, fam: str, native: str, onboard: int | None) -> bars.Columns:
        """Daily bars from the month files: around onboardDate when known, else all of them."""
        months = sorted(name.rsplit("-", 2)[-2] + "-" + name.rsplit("-", 1)[-1][:2]
                        for name in await self.listing(f"data/{fam}/monthly/klines/{native}/1d/")
                        if name.endswith(".zip"))
        parts: list[bars.Columns] = []
        if onboard is not None:
            onboard_month = _month_label(onboard)
            for label in reversed([m for m in months if m <= onboard_month]):
                rows = await self.rows(f"{FILES}/{fam}/monthly/klines/{native}/1d/{native}-1d-{label}.zip")
                columns = kline_columns(rows or [], DAY_NS, 7 if fam == "futures/cm" else 5)
                parts.append(columns)
                real = bars.take(columns, ~filler(columns)) if bars.length(columns) else columns
                if bars.length(real) and int(real["time"][0]) < onboard:
                    break  # going back month by month: this month holds the last real trade before onboard
        else:
            for label in months:
                rows = await self.rows(f"{FILES}/{fam}/monthly/klines/{native}/1d/{native}-1d-{label}.zip")
                parts.append(kline_columns(rows or [], DAY_NS, 7 if fam == "futures/cm" else 5))
        merged = {**bars.empty(), "trades": np.empty(0, dtype=np.float64)}
        for part in parts:
            merged = bars.merge(merged, part) if bars.length(merged) else part
        return merged

    async def delisted(self, fam: str, known: set[str]) -> list[str]:
        """Codes with files but no longer in Binance's catalog."""
        return [name for name in await self.listing(f"data/{fam}/monthly/klines/") if name and name not in known]


def _stream_kline_zip(
    fp,
    step: int,
    volume_column: int = 5,
    *,
    start: int | None = None,
    end: int | None = None,
) -> bars.Columns:
    """Stream-parse a Binance kline zip/gz/csv directly into compact typed arrays (no giant Python row list)."""
    times = array.array("q")
    opens = array.array("d")
    highs = array.array("d")
    lows = array.array("d")
    closes = array.array("d")
    vols = array.array("d")
    trades_arr = array.array("d")
    turnovers = array.array("d")
    buy_vols = array.array("d")
    has_turnover = False
    has_buy = False
    buy_idx = 9 if volume_column == 5 else 10

    def _consume(reader) -> None:
        nonlocal has_turnover, has_buy
        checked_header = False
        for line in reader:
            if len(line) < 6:
                continue
            first_col = line[0].strip()
            if not checked_header:
                checked_header = True
                if not first_col.lstrip("-").replace(".", "", 1).isdigit() and ":" not in first_col:
                    continue
            try:
                ts_ns = _instant(first_col)
            except (ValueError, TypeError):
                continue
            if start is not None and ts_ns < start:
                continue
            if end is not None and ts_ns >= end:
                continue
            try:
                o = float(line[1])
                h = float(line[2])
                lo = float(line[3])
                c = float(line[4])
                v = float(line[volume_column])
            except (ValueError, IndexError):
                continue
            times.append(ts_ns)
            opens.append(o)
            highs.append(h)
            lows.append(lo)
            closes.append(c)
            vols.append(v)
            tr = float(line[8]) if len(line) > 8 and line[8] != "" else math.nan
            trades_arr.append(tr)
            if volume_column == 5:
                to = float(line[7]) if len(line) > 7 and line[7] != "" else math.nan
                turnovers.append(to)
                if not math.isnan(to):
                    has_turnover = True
            bv = float(line[buy_idx]) if len(line) > buy_idx and line[buy_idx] != "" else math.nan
            buy_vols.append(bv)
            if not math.isnan(bv):
                has_buy = True

    magic = fp.read(2)
    fp.seek(0)
    if magic == b"PK":
        with zipfile.ZipFile(fp) as zf:
            name = next(n for n in zf.namelist() if n.endswith(".csv"))
            with zf.open(name) as raw_fp:
                _consume(csv.reader(io.TextIOWrapper(raw_fp, encoding="utf-8", errors="replace", newline="")))
    elif magic == b"\x1f\x8b":
        with gzip.GzipFile(fileobj=fp) as gz_fp:
            _consume(csv.reader(io.TextIOWrapper(gz_fp, encoding="utf-8", errors="replace", newline="")))
    else:
        _consume(csv.reader(io.TextIOWrapper(fp, encoding="utf-8", errors="replace", newline="")))

    if not times:
        return {**bars.empty(), "trades": np.empty(0, dtype=np.float64)}
    t_np = np.frombuffer(times, dtype=np.int64).copy()
    v_np = np.frombuffer(vols, dtype=np.float64).copy()
    cols: bars.Columns = {
        "time": t_np,
        "close_time": t_np + step,
        "open": np.frombuffer(opens, dtype=np.float64).copy(),
        "high": np.frombuffer(highs, dtype=np.float64).copy(),
        "low": np.frombuffer(lows, dtype=np.float64).copy(),
        "close": np.frombuffer(closes, dtype=np.float64).copy(),
        "volume": v_np,
        "trades": np.frombuffer(trades_arr, dtype=np.float64).copy(),
    }
    if volume_column == 5 and has_turnover:
        cols["turnover"] = np.frombuffer(turnovers, dtype=np.float64).copy()
    if has_buy:
        bv_np = np.frombuffer(buy_vols, dtype=np.float64).copy()
        cols["buyVolume"] = bv_np
        cols["sellVolume"] = np.where(
            np.isnan(bv_np) | np.isnan(v_np), np.nan, np.maximum(0.0, v_np - bv_np)
        )
    return bars.sort_unique(cols)


def _iter_binance_agg_trades(fp, start: int | None, end: int | None, instrument: dict | None):
    """Yield ``(ts_ns, px, sz, side_int, trade_id)`` from a Binance ``aggTrades`` zip/gz/csv stream."""
    from ..microstructure import normalize_timestamp_ns, normalize_trade_side
    from .crypto_live import trade_base_size

    def _rows(reader):
        for line in reader:
            if len(line) < 7:
                continue
            tid = line[0].strip()
            if tid.lower() in ("agg_trade_id", "id"):
                continue
            try:
                ts_ns = normalize_timestamp_ns(line[5])
                if (start is not None and ts_ns < start) or (end is not None and ts_ns >= end):
                    continue
                px, raw_sz = float(line[1]), float(line[2])
            except (ValueError, TypeError):
                continue
            sz = trade_base_size(instrument, raw_sz, px) if instrument is not None else raw_sz
            side_int, _ = normalize_trade_side("binance", is_buyer_maker=line[6].strip().lower() in ("true", "1"))
            yield ts_ns, px, sz, side_int, tid

    magic = fp.read(2)
    fp.seek(0)
    if magic == b"PK":
        with zipfile.ZipFile(fp) as zf:
            name = next(n for n in zf.namelist() if n.endswith(".csv"))
            with zf.open(name) as raw_fp:
                yield from _rows(csv.reader(io.TextIOWrapper(raw_fp, encoding="utf-8", errors="replace", newline="")))
    elif magic == b"\x1f\x8b":
        with gzip.GzipFile(fileobj=fp) as gz_fp:
            yield from _rows(csv.reader(io.TextIOWrapper(gz_fp, encoding="utf-8", errors="replace", newline="")))
    else:
        yield from _rows(csv.reader(io.TextIOWrapper(fp, encoding="utf-8", errors="replace", newline="")))


def _stream_binance_agg_trades_to_bars(
    fp,
    step_ns: int = NS,
    *,
    start: int | None = None,
    end: int | None = None,
    instrument: dict | None = None,
) -> bars.Columns:
    """Stream Binance ``aggTrades`` zip/gz/csv directly into ``TradeBarAggregator`` (no raw trades kept in RAM)."""
    agg = tick_agg.TradeBarAggregator(step_ns, start=start, end=end)
    for ts_ns, px, sz, side_int, _tid in _iter_binance_agg_trades(fp, start, end, instrument):
        agg.add(ts_ns, px, sz, side_int)
    return agg.finish()


def _parse_binance_agg_trades_file(
    fp,
    *,
    start: int | None = None,
    end: int | None = None,
    instrument: dict | None = None,
) -> dict[str, np.ndarray]:
    """Stream-parse a Binance ``aggTrades`` zip/gz/csv file object in bounded batches (no full-file RAM buffer)."""
    parts: list[tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]] = []
    bt: list[int] = []
    bp: list[float] = []
    bs: list[float] = []
    bd: list[int] = []
    bi: list[str] = []
    for ts_ns, px, sz, side_int, tid in _iter_binance_agg_trades(fp, start, end, instrument):
        bt.append(ts_ns)
        bp.append(px)
        bs.append(sz)
        bd.append(side_int)
        bi.append(tid)
        if len(bt) >= 65_536:
            parts.append((
                np.asarray(bt, dtype=np.int64), np.asarray(bp, dtype=np.float64),
                np.asarray(bs, dtype=np.float64), np.asarray(bd, dtype=np.int8), np.asarray(bi, dtype=object),
            ))
            bt.clear(); bp.clear(); bs.clear(); bd.clear(); bi.clear()
    if bt:
        parts.append((
            np.asarray(bt, dtype=np.int64), np.asarray(bp, dtype=np.float64),
            np.asarray(bs, dtype=np.float64), np.asarray(bd, dtype=np.int8), np.asarray(bi, dtype=object),
        ))
    if not parts:
        return {
            "time": np.empty(0, dtype=np.int64),
            "price": np.empty(0, dtype=np.float64),
            "size": np.empty(0, dtype=np.float64),
            "side": np.empty(0, dtype=np.int8),
        }
    t_arr = parts[0][0] if len(parts) == 1 else np.concatenate([p[0] for p in parts])
    p_arr = parts[0][1] if len(parts) == 1 else np.concatenate([p[1] for p in parts])
    s_arr = parts[0][2] if len(parts) == 1 else np.concatenate([p[2] for p in parts])
    side_arr = parts[0][3] if len(parts) == 1 else np.concatenate([p[3] for p in parts])
    id_arr = parts[0][4] if len(parts) == 1 else np.concatenate([p[4] for p in parts])
    order = np.argsort(t_arr, kind="mergesort")
    return {
        "time": t_arr[order],
        "price": p_arr[order],
        "size": s_arr[order],
        "side": side_arr[order],
        "trade_id": id_arr[order],
    }


def _metric_columns(rows: list[list[str]], kind: str, *, inverse: bool = False, contract_size: float = 1.0) -> dict:
    header = ["create_time", "symbol", "sum_open_interest", "sum_open_interest_value",
              "count_toptrader_long_short_ratio", "sum_toptrader_long_short_ratio", "count_long_short_ratio",
              "sum_taker_long_short_vol_ratio"]
    columns = {"time": np.asarray([_instant(row[0]) for row in rows], dtype=np.int64)}
    if kind == "open_interest" and inverse:
        # Coin-M daily metrics CSV reports contracts in sum_open_interest and base coin (e.g. BTC) in sum_open_interest_value.
        idx_contracts = header.index("sum_open_interest")
        idx_base = header.index("sum_open_interest_value")
        contracts = np.asarray(
            [float(row[idx_contracts]) if row[idx_contracts] not in ("", None) else np.nan for row in rows],
            dtype=np.float64,
        )
        base_val = np.asarray(
            [float(row[idx_base]) if row[idx_base] not in ("", None) else np.nan for row in rows],
            dtype=np.float64,
        )
        columns["value"] = base_val
        columns["valueQuote"] = contracts * float(contract_size or 1.0)
        metric_cols = [columns["value"], columns["valueQuote"]]
    else:
        for name in METRICS[kind]:
            index = header.index(name)
            columns[_column(kind, name)] = np.asarray(
                [float(row[index]) if row[index] not in ("", None) else np.nan for row in rows], dtype=np.float64)
        metric_cols = [columns[_column(kind, name)] for name in METRICS[kind]]
    if metric_cols and len(columns["time"]):
        valid = np.zeros(len(columns["time"]), dtype=bool)
        for arr in metric_cols:
            valid |= ~np.isnan(arr)
        columns = bars.take(columns, valid)
    return bars.sort_unique(columns)


def _column(kind: str, name: str) -> str:
    if kind == "open_interest":
        return "value" if name == "sum_open_interest" else "valueQuote"
    return "ratio"
