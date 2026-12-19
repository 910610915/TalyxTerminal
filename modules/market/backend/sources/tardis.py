"""Tardis.dev historical crypto trades and incremental L2 order-book source (``tardis``).

Key operational facts:
- The 1st day of every month is publicly accessible without an API key; other dates require
  an optional Tardis API key (``Authorization: Bearer <key>``).
- Tardis CDN returns HTTP 404 to ``HEAD`` requests — ALWAYS use streaming ``GET`` (never ``HEAD``).
- ``trades`` CSV columns: ``exchange,symbol,timestamp,local_timestamp,id,side,price,amount``
  where ``timestamp`` is epoch microseconds (converted to nanoseconds via ``* 1000``).
- ``incremental_book_L2`` CSV columns: ``exchange,symbol,timestamp,local_timestamp,is_snapshot,side,price,amount``.
"""

from __future__ import annotations

import csv
import gzip
import io
import zipfile
import zlib
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
from talyx_sdk.i18n import mark, t

from ..common import NS, MarketError
from ..microstructure import bin_order_book, normalize_timestamp_ns, normalize_trade_side
from ..routing import in_worker
from .base import History, Source, Target, coverage, empty_history, row

BASE_URL = "https://datasets.tardis.dev/v1"

# Mapping from Market (venueId, marketType, contractOrientation) to Tardis exchange slug.
TARDIS_EXCHANGES = {
    ("binance", "spot", "none"): "binance",
    ("binance", "swap", "linear"): "binance-futures",
    ("binance", "future", "linear"): "binance-futures",
    ("binance", "swap", "inverse"): "binance-delivery",
    ("okx", "spot", "none"): "okex",
    ("okx", "swap", "linear"): "okex-swap",
    ("okx", "swap", "inverse"): "okex-swap",
    ("bybit", "spot", "none"): "bybit-spot",
    ("bybit", "swap", "linear"): "bybit",
    ("coinbase", "spot", "none"): "coinbase",
    ("deribit", "swap", "inverse"): "deribit",
    ("deribit", "future", "inverse"): "deribit",
    ("gate", "spot", "none"): "gate-io",
    ("gate", "swap", "linear"): "gate-io-futures",
    ("kraken", "spot", "none"): "kraken",
    ("bitget", "spot", "none"): "bitget",
    ("bitget", "swap", "linear"): "bitget-futures",
    ("kucoin", "spot", "none"): "kucoin",
    ("htx", "spot", "none"): "huobi",
    ("htx", "swap", "linear"): "huobi-dm-linear-swap",
}


def tardis_exchange_of(instrument: dict) -> str | None:
    key = (
        instrument.get("venueId", "").lower(),
        instrument.get("marketType", "spot").lower(),
        instrument.get("contractOrientation", "none").lower(),
    )
    return TARDIS_EXCHANGES.get(key)


def tardis_symbol_of(instrument: dict) -> str:
    native = instrument.get("nativeId")
    if native:
        return str(native)
    return instrument["symbol"].split(":", 1)[0].replace("/", "")


def parse_tardis_trades_csv(
    body: bytes,
    *,
    venue: str = "tardis",
    instrument: dict | None = None,
) -> dict[str, np.ndarray]:
    """Parse Tardis ``trades`` ``.csv.gz`` (or raw CSV) bytes into ``{time, price, size, side}`` arrays."""
    from .crypto_live import trade_base_size

    times: list[int] = []
    prices: list[float] = []
    sizes: list[float] = []
    sides: list[int] = []

    def _consume(reader) -> None:
        header = next(reader, None)
        if not header:
            return
        cols = {name.strip().lower(): i for i, name in enumerate(header)}
        i_ts = cols.get("timestamp", 2)
        i_side = cols.get("side", 5)
        i_px = cols.get("price", 6)
        i_amt = cols.get("amount", 7)
        for line in reader:
            if len(line) <= max(i_ts, i_side, i_px, i_amt):
                continue
            try:
                ts_ns = normalize_timestamp_ns(line[i_ts])
                px = float(line[i_px])
                raw_sz = float(line[i_amt])
            except (ValueError, TypeError):
                continue
            sz = trade_base_size(instrument, raw_sz, px) if instrument is not None else raw_sz
            # Tardis already normalizes aggressor side to "buy"/"sell" (even for Coinbase).
            side_int, _ = normalize_trade_side("tardis", line[i_side])
            times.append(ts_ns)
            prices.append(px)
            sizes.append(sz)
            sides.append(side_int)

    if body[:2] == b"\x1f\x8b":
        with gzip.GzipFile(fileobj=io.BytesIO(body)) as gz_fp:
            _consume(csv.reader(io.TextIOWrapper(gz_fp, encoding="utf-8", errors="replace", newline="")))
    else:
        _consume(csv.reader(io.StringIO(body.decode("utf-8", errors="replace"))))
    if not times:
        return {"time": np.empty(0, np.int64), "price": np.empty(0, np.float64),
                "size": np.empty(0, np.float64), "side": np.empty(0, np.int8)}
    t_arr = np.asarray(times, dtype=np.int64)
    order = np.argsort(t_arr, kind="mergesort")
    return {
        "time": t_arr[order],
        "price": np.asarray(prices, dtype=np.float64)[order],
        "size": np.asarray(sizes, dtype=np.float64)[order],
        "side": np.asarray(sides, dtype=np.int8)[order],
    }


def parse_binance_agg_trades_csv(
    body: bytes,
    *,
    start: int | None = None,
    end: int | None = None,
    instrument: dict | None = None,
) -> dict[str, np.ndarray]:
    """Parse Binance ``aggTrades`` ``.zip`` or raw CSV into ``{time, price, size, side}`` arrays.

    Columns: ``agg_trade_id, price, quantity, first_trade_id, last_trade_id, transact_time, is_buyer_maker[, is_best_match]``.
    Handles both pre-2025 ms and 2025+ µs timestamps automatically, streams zip entries line by line,
    and converts contract quantities to base currency when ``instrument`` is provided.
    """
    from .crypto_live import trade_base_size

    parts_t: list[np.ndarray] = []
    parts_p: list[np.ndarray] = []
    parts_s: list[np.ndarray] = []
    parts_side: list[np.ndarray] = []
    buf_t: list[int] = []
    buf_p: list[float] = []
    buf_s: list[float] = []
    buf_side: list[int] = []
    batch_rows = 65_536

    def _flush() -> None:
        if not buf_t:
            return
        parts_t.append(np.asarray(buf_t, dtype=np.int64))
        parts_p.append(np.asarray(buf_p, dtype=np.float64))
        parts_s.append(np.asarray(buf_s, dtype=np.float64))
        parts_side.append(np.asarray(buf_side, dtype=np.int8))
        buf_t.clear()
        buf_p.clear()
        buf_s.clear()
        buf_side.clear()

    def _consume(reader) -> None:
        for line in reader:
            if len(line) < 7:
                continue
            if line[0].strip().lower() in ("agg_trade_id", "id"):
                continue
            try:
                ts_ns = normalize_timestamp_ns(line[5])
            except (ValueError, TypeError):
                continue
            if start is not None and ts_ns < start:
                continue
            if end is not None and ts_ns >= end:
                continue
            try:
                px = float(line[1])
                raw_sz = float(line[2])
            except (ValueError, TypeError):
                continue
            sz = trade_base_size(instrument, raw_sz, px) if instrument is not None else raw_sz
            ibm = line[6].strip().lower() in ("true", "1")
            side_int, _ = normalize_trade_side("binance", is_buyer_maker=ibm)
            buf_t.append(ts_ns)
            buf_p.append(px)
            buf_s.append(sz)
            buf_side.append(side_int)
            if len(buf_t) >= batch_rows:
                _flush()

    if body[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(body)) as zf:
            name = next(n for n in zf.namelist() if n.endswith(".csv"))
            with zf.open(name) as raw_fp:
                _consume(csv.reader(io.TextIOWrapper(raw_fp, encoding="utf-8", errors="replace", newline="")))
    elif body[:2] == b"\x1f\x8b":
        with gzip.GzipFile(fileobj=io.BytesIO(body)) as gz_fp:
            _consume(csv.reader(io.TextIOWrapper(gz_fp, encoding="utf-8", errors="replace", newline="")))
    else:
        _consume(csv.reader(io.StringIO(body.decode("utf-8", errors="replace"))))

    _flush()
    if not parts_t:
        return {
            "time": np.empty(0, dtype=np.int64),
            "price": np.empty(0, dtype=np.float64),
            "size": np.empty(0, dtype=np.float64),
            "side": np.empty(0, dtype=np.int8),
        }
    t_arr = parts_t[0] if len(parts_t) == 1 else np.concatenate(parts_t)
    p_arr = parts_p[0] if len(parts_p) == 1 else np.concatenate(parts_p)
    s_arr = parts_s[0] if len(parts_s) == 1 else np.concatenate(parts_s)
    side_arr = parts_side[0] if len(parts_side) == 1 else np.concatenate(parts_side)
    order = np.argsort(t_arr, kind="mergesort")
    return {
        "time": t_arr[order],
        "price": p_arr[order],
        "size": s_arr[order],
        "side": side_arr[order],
    }


def parse_tardis_incremental_book_l2(body: bytes, *, price_step: float | None = None) -> dict[str, np.ndarray]:
    """Replay Tardis ``incremental_book_L2`` ``.csv.gz`` into 1-minute price-binned order-book snapshots."""
    import json

    from ..microstructure import _auto_price_step

    bids: dict[float, float] = {}
    asks: dict[float, float] = {}
    snaps_t: list[int] = []
    snaps_lvl: list[str] = []
    current_minute: int | None = None
    minute_ns = 60 * NS
    resolved_step: float | None = price_step if (price_step is not None and price_step > 0) else None
    prev_is_snap = False

    def _emit(minute_ts: int) -> None:
        nonlocal resolved_step
        if resolved_step is None:
            sample = list(bids.keys())[:20] + list(asks.keys())[:20]
            resolved_step = _auto_price_step(np.asarray(sample, dtype=np.float64)) if sample else 0.01
        binned = bin_order_book(list(bids.items()), list(asks.items()), resolved_step)
        snaps_t.append(minute_ts)
        snaps_lvl.append(json.dumps(binned, separators=(",", ":")))

    def _consume(reader) -> None:
        nonlocal current_minute, prev_is_snap
        header = next(reader, None)
        if not header:
            return
        for line in reader:
            if len(line) < 8:
                continue
            try:
                ts_ns = normalize_timestamp_ns(line[2])
                is_snap = line[4].strip().lower() == "true"
                side = line[5].strip().lower()
                px = float(line[6])
                amt = float(line[7])
            except (ValueError, TypeError):
                continue
            bucket = ts_ns - (ts_ns % minute_ns)
            if current_minute is not None and bucket > current_minute:
                _emit(current_minute)
            current_minute = bucket
            if is_snap and not prev_is_snap:
                bids.clear()
                asks.clear()
            prev_is_snap = is_snap
            book = bids if side == "bid" else asks
            if amt <= 0:
                book.pop(px, None)
            else:
                book[px] = amt

    if body[:2] == b"\x1f\x8b":
        with gzip.GzipFile(fileobj=io.BytesIO(body)) as gz_fp:
            _consume(csv.reader(io.TextIOWrapper(gz_fp, encoding="utf-8", errors="replace", newline="")))
    else:
        _consume(csv.reader(io.StringIO(body.decode("utf-8", errors="replace"))))
    if current_minute is not None:
        _emit(current_minute)
    return {
        "time": np.asarray(snaps_t, dtype=np.int64),
        "levels": np.asarray(snaps_lvl, dtype=object),
    }


class TardisSource(Source):
    """Tardis.dev historical crypto trades and L2 order books (1st of each month free, streaming GET only)."""

    id = "tardis"
    base_url = BASE_URL
    descriptor = {
        "name": "Tardis.dev",
        "sourceIds": ["tardis"],
        "kinds": ["trades", "order_book"],
        "assetClasses": ["crypto"],
        "credentials": "optional",
        "paid": True,
        "supports": ["history", "configure"],
        "settings": [
            {"name": "apiKey", "label": mark("Tardis API key (optional for 1st of month)"),
             "type": "string", "secret": True, "required": False},
        ],
    }
    secret_settings = ("apiKey",)

    async def describe(self, source_id: str) -> dict:
        by_types: dict[tuple[str, ...], list[str]] = {}
        venue_types: dict[str, set[str]] = {}
        for venue, mtype, _orient in TARDIS_EXCHANGES:
            venue_types.setdefault(venue, set()).add(mtype)
        for venue, types in sorted(venue_types.items()):
            by_types.setdefault(tuple(sorted(types)), []).append(venue)
        rows: list[dict] = []
        for mtypes, venues in sorted(by_types.items()):
            scope = {"venues": venues, "marketTypes": list(mtypes)}
            rows.append(row(scope, "trades", [("1m", "2019-04-01", 100000)]))
            rows.append(row(scope, "order_book", [("1m", "2019-04-01", 1440)]))
        return coverage(
            rows,
            concurrency=2,
            rpm=None,
            plan="Full" if self.key_configured else "1st of month free (API key required for other dates)",
        )

    def note(self, source_id: str, kind: str) -> str | None:
        if not self.key_configured:
            return t("Without an API key, Tardis.dev only serves the 1st day of each month; other dates require a Tardis API key (HTTP 402).")
        return None

    def estimate_hint(self, start: int, end: int) -> str | None:
        """Warn callers during estimation when an unkeyed Tardis request spans non-1st-of-month dates."""
        if self.key_configured or end <= start:
            return None
        day = datetime.fromtimestamp(max(start, 0) // NS, UTC).date()
        end_day = datetime.fromtimestamp(max(end - 1, 0) // NS, UTC).date()
        if day != end_day or day.day != 1:
            return self.note(self.id, "trades")
        return None

    async def probe(self, source_id: str) -> dict[str, Any]:
        """Connectivity check via streaming GET (NEVER HEAD, which Tardis CDN rejects with 404)."""
        key = await self.secret(self.id, "apiKey")
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        # Use a tiny known 1st-of-month free dataset with Range header (streaming GET, never HEAD!).
        url = f"{self.base_url}/binance-futures/trades/2026/11/01/BTCUSDT.csv.gz"
        status, _body, resp_headers = await self.egress.request(
            self.id, url, method="GET", headers={**headers, "Range": "bytes=0-63"},
            accept_status=(200, 206), timeout=15,
        )
        return {"status": status, "contentLength": resp_headers.get("content-length")}

    async def history(self, source_id: str, target: Target, kind: str, timeframe: str | None, price_basis: str,
                      start: int, end: int, archive: tuple[str, int] | None = None) -> History:
        if kind not in ("trades", "order_book"):
            raise MarketError("unsupported", t("Tardis does not provide {kind}", kind=kind), source_id=self.id)
        ex = tardis_exchange_of(target.instrument)
        if ex is None:
            return empty_history("source_has_none")
        sym = tardis_symbol_of(target.instrument)
        day = datetime.fromtimestamp(max(start, 0) // NS, UTC).date()
        end_day = datetime.fromtimestamp(max(end - 1, 0) // NS, UTC).date()
        next_day = day + timedelta(days=1)
        nxt = int(datetime(next_day.year, next_day.month, next_day.day, tzinfo=UTC).timestamp()) * NS
        nxt_out = nxt if next_day <= end_day else None

        key = await self.secret(self.id, "apiKey")
        if not key and day.day != 1:
            raise MarketError(
                "payment_required",
                t("Tardis free access covers the 1st of each month; add a Tardis API key for {day}", day=day.isoformat()),
                source_id=self.id,
                status=402,
            )
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        dtype = "trades" if kind == "trades" else "incremental_book_L2"
        url = f"{self.base_url}/{ex}/{dtype}/{day.year:04d}/{day.month:02d}/{day.day:02d}/{sym}.csv.gz"
        # Always GET (never HEAD).
        status, body, _resp = await self.egress.request(
            self.id, url, method="GET", headers=headers, accept_status=(404,), timeout=120,
        )
        if status == 404 or not body:
            return History({}, next=nxt_out, empty_reason=None if nxt_out else "source_has_none")
        try:
            if kind == "trades":
                cols = await in_worker(parse_tardis_trades_csv, body, instrument=target.instrument)
            else:
                cols = await in_worker(parse_tardis_incremental_book_l2, body, price_step=None)
        except (gzip.BadGzipFile, zlib.error, OSError, EOFError, ValueError) as exc:
            raise MarketError(
                "source_unavailable",
                t("Tardis file {value} is unreadable: {exc}", value=url.rsplit("/", 1)[-1], exc=exc),
                source_id=self.id,
            ) from exc
        if len(cols["time"]) == 0:
            return History({}, next=nxt_out, empty_reason=None if nxt_out else "source_has_none")
        mask = (cols["time"] >= start) & (cols["time"] < end)
        filtered = {k: v[mask] for k, v in cols.items()}
        if len(filtered["time"]) == 0:
            return History({}, next=nxt_out, empty_reason=None if nxt_out else "source_has_none")
        return History(filtered, next=nxt_out)
