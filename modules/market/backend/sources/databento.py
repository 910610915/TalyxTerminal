"""Databento historical API (paid, billed by usage): US equity bars from the exchanges' own feeds.

``POST hist.databento.com/v0/timeseries.get_range`` with HTTP basic auth (the key as user
name), ``dataset`` (XNAS.ITCH: Nasdaq TotalView-ITCH from 2018-05-01; EQUS.MINI: Databento US Equities Mini, one
composite of several exchanges' and ATSs' feeds from 2023-03-28, which replaced the retired DBEQ.BASIC bundle;
EQUS.SUMMARY: consolidated daily bars only, from 2024-07-01), ``schema`` (ohlcv-1m or ohlcv-1d), ``symbols`` and
``stype_in=raw_symbol``; with
``encoding=json``, ``pretty_px`` and ``pretty_ts`` each line is one bar ``{"hd": {"ts_event":
ISO time, "rtype", "publisher_id", "instrument_id"}, "open": "192.900000000", ..., "volume":
"50080539"}`` stamped at the bar's start. Daily bars are UTC days, which are the trading
dates of US sessions. Market builds session-aligned hours from regular-session minutes.
"""

from __future__ import annotations

import base64
import io
import json
from datetime import UTC, datetime

import numpy as np
from talyx_sdk.i18n import mark, t

from .. import bars, calendars
from ..common import DAY_NS, NS, MarketError, now_ns
from ..data_fill import build_payment_required_remedy
from ..routing import FREE_BILLING, BillingPolicy, in_worker
from .base import History, MeteredSource, coverage, empty_history, row, rpm_setting

URL = "https://hist.databento.com/v0/timeseries.get_range"
LIST_DATASETS_URL = "https://hist.databento.com/v0/metadata.list_datasets"
GET_COST_URL = "https://hist.databento.com/v0/metadata.get_cost"
_SCHEMA = {"1s": "ohlcv-1s", "1m": "ohlcv-1m", "1d": "ohlcv-1d"}
_DATASETS = {"XNAS.ITCH": "2018-05-01", "EQUS.MINI": "2023-03-28", "EQUS.SUMMARY": "2024-07-01"}
_BATCH_ROWS = 65_536
_BAR_CHUNK_NS = {
    "1s": DAY_NS,
    "1m": 30 * DAY_NS,
    "1d": 3650 * DAY_NS,
}
_TRADES_CHUNK_NS = DAY_NS
_BOOK_CHUNK_NS = 4 * 3600 * NS


def parse_databento_trades_jsonl(body: bytes) -> dict[str, np.ndarray]:
    """Stream-parse Databento ``trades`` JSON-lines response into bounded-RAM ``{time, price, size, side}`` arrays."""
    parts_t: list[np.ndarray] = []
    parts_p: list[np.ndarray] = []
    parts_s: list[np.ndarray] = []
    parts_side: list[np.ndarray] = []
    buf_t: list[int] = []
    buf_p: list[float] = []
    buf_s: list[float] = []
    buf_side: list[int] = []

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

    for raw_line in io.BytesIO(body):
        line = raw_line.strip()
        if not line:
            continue
        item = json.loads(line)
        hd = item.get("hd") or {}
        ts_raw = hd.get("ts_event") or item.get("ts_event")
        if ts_raw is None:
            continue
        px_raw = item.get("price")
        sz_raw = item.get("size")
        if px_raw is None or sz_raw is None:
            continue
        px = float(px_raw)
        sz = float(sz_raw)
        if px <= 0 or sz <= 0:
            continue
        side_ch = str(item.get("side") or "").strip().upper()
        # Databento MBP/Trades side: 'B' = Bid/Buy aggressor (+1), 'A' = Ask/Sell aggressor (-1), 'N' = None (0).
        side_int = 1 if side_ch == "B" else -1 if side_ch == "A" else 0
        buf_t.append(_ns(ts_raw))
        buf_p.append(px)
        buf_s.append(sz)
        buf_side.append(side_int)
        if len(buf_t) >= _BATCH_ROWS:
            _flush()
    _flush()
    if not parts_t:
        return {
            "time": np.empty(0, np.int64),
            "price": np.empty(0, np.float64),
            "size": np.empty(0, np.float64),
            "side": np.empty(0, np.int8),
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


def parse_databento_mbp10_jsonl(body: bytes, *, price_step: float | None = None) -> dict[str, np.ndarray]:
    """Aggregate Databento ``mbp-10`` JSON-lines snapshots into 1-minute price-binned ``order_book`` rows."""
    from ..microstructure import _auto_price_step, bin_order_book

    snaps_t: list[int] = []
    snaps_lvl: list[str] = []
    current_minute: int | None = None
    last_bids: list[tuple[float, float]] = []
    last_asks: list[tuple[float, float]] = []
    minute_ns = 60 * NS
    resolved_step: float | None = price_step if (price_step is not None and price_step > 0) else None

    def _emit(minute_ts: int) -> None:
        nonlocal resolved_step
        if not last_bids and not last_asks:
            return
        if resolved_step is None:
            sample = [p for p, _ in last_bids[:10]] + [p for p, _ in last_asks[:10]]
            resolved_step = _auto_price_step(np.asarray(sample, dtype=np.float64)) if sample else 0.01
        binned = bin_order_book(last_bids, last_asks, resolved_step)
        snaps_t.append(minute_ts)
        snaps_lvl.append(json.dumps(binned, separators=(",", ":")))

    for raw_line in io.BytesIO(body):
        line = raw_line.strip()
        if not line:
            continue
        item = json.loads(line)
        hd = item.get("hd") or {}
        ts_raw = hd.get("ts_event") or item.get("ts_event")
        if ts_raw is None:
            continue
        ts_ns = _ns(ts_raw)
        bucket = ts_ns - (ts_ns % minute_ns)
        if current_minute is not None and bucket > current_minute:
            _emit(current_minute)
        current_minute = bucket

        bids: list[tuple[float, float]] = []
        asks: list[tuple[float, float]] = []
        levels = item.get("levels")
        if isinstance(levels, list):
            for lvl in levels:
                if not isinstance(lvl, dict):
                    continue
                bp, bs = lvl.get("bid_px"), lvl.get("bid_sz")
                ap, asz = lvl.get("ask_px"), lvl.get("ask_sz")
                if bp not in (None, "") and bs not in (None, ""):
                    bp_f, bs_f = float(bp), float(bs)
                    if bp_f > 0 and bs_f > 0:
                        bids.append((bp_f, bs_f))
                if ap not in (None, "") and asz not in (None, ""):
                    ap_f, asz_f = float(ap), float(asz)
                    if ap_f > 0 and asz_f > 0:
                        asks.append((ap_f, asz_f))
        else:
            for idx in range(10):
                bp, bs = item.get(f"bid_px_{idx:02d}"), item.get(f"bid_sz_{idx:02d}")
                ap, asz = item.get(f"ask_px_{idx:02d}"), item.get(f"ask_sz_{idx:02d}")
                if bp not in (None, "") and bs not in (None, ""):
                    bp_f, bs_f = float(bp), float(bs)
                    if bp_f > 0 and bs_f > 0:
                        bids.append((bp_f, bs_f))
                if ap not in (None, "") and asz not in (None, ""):
                    ap_f, asz_f = float(ap), float(asz)
                    if ap_f > 0 and asz_f > 0:
                        asks.append((ap_f, asz_f))
        last_bids, last_asks = bids, asks
    if current_minute is not None:
        _emit(current_minute)
    return {
        "time": np.asarray(snaps_t, dtype=np.int64),
        "levels": np.asarray(snaps_lvl, dtype=object),
    }


class DatabentoSource(MeteredSource):
    default_rpm = 100
    usage_billed = True
    accepts_billing_policy = True
    estimated_rows_per_sec = 20_000.0
    id = "databento"
    list_datasets_url = LIST_DATASETS_URL
    get_cost_url = GET_COST_URL
    history_url = URL
    descriptor = {"name": "Databento", "sourceIds": ["databento"], "kinds": ["bars", "trades", "order_book"],
                  "assetClasses": ["equity", "fund"], "credentials": "required", "paid": True, "usageBilled": True,
                  "supports": ["history", "configure"],
                  "settings": [rpm_setting(100), {"name": "apiKey", "label": mark("Databento API key"), "type": "string", "secret": True,
                                "required": True},
                               {"name": "dataset", "label": mark("Dataset (billed per use)"), "type": "choice",
                                "choices": list(_DATASETS), "secret": False, "required": True, "default": "XNAS.ITCH"}]}
    secret_settings = ("apiKey",)

    def _dataset(self) -> str:
        value = self.settings.get("dataset") or "XNAS.ITCH"
        if value not in _DATASETS:
            raise MarketError("invalid_input", t("Databento dataset {value} is not supported", value=value), source_id=self.id)
        return value

    def _schema_for(self, kind: str, timeframe: str | None) -> str | None:
        dataset = self._dataset()
        if kind == "bars":
            if dataset == "EQUS.SUMMARY" and timeframe != "1d":
                return None
            return _SCHEMA.get(timeframe or "")
        if dataset == "EQUS.SUMMARY":
            return None
        if kind == "trades":
            return "trades"
        if kind == "order_book":
            return "mbp-10"
        return None

    async def _auth_headers(self) -> dict[str, str]:
        key = await self.secret(self.id, "apiKey")
        if not key:
            raise MarketError("unauthorized", t("Databento needs an API key"), source_id=self.id)
        auth = base64.b64encode(f"{key}:".encode()).decode()
        return {"Authorization": f"Basic {auth}"}

    async def probe(self, source_id: str) -> list[str]:
        """Free connectivity check using metadata.list_datasets — NEVER triggers paid historical billing."""
        headers = await self._auth_headers()
        data = await self.egress.json(self.id, self.list_datasets_url, headers=headers, timeout=15)
        if not isinstance(data, list):
            raise MarketError("source_unavailable", t("Databento metadata.list_datasets returned an unexpected response"),
                              source_id=self.id)
        return data

    async def _query_cost(self, headers: dict[str, str], schema: str, symbols: list[str], begin: int, stop: int) -> float:
        if not symbols or stop <= begin:
            return 0.0
        params = {
            "dataset": self._dataset(),
            "schema": schema,
            "symbols": ",".join(symbols),
            "stype_in": "raw_symbol",
            "start": _iso(max(begin, 0)),
            "end": _iso(stop),
        }
        body = await self.egress.bytes(self.id, self.get_cost_url, method="POST", data=params,
                                       headers=headers, timeout=20)
        text = body.decode("utf-8", errors="replace").strip()
        try:
            parsed = json.loads(text)
            return float(parsed if isinstance(parsed, (int, float)) else parsed.get("cost", 0.0))
        except (ValueError, TypeError, AttributeError):
            return float(text) if text else 0.0

    async def estimate_cost(self, source_id: str, symbols: list[str], timeframe: str | None, start: int, end: int,
                            *, kind: str = "bars", targets: list | None = None) -> float:
        """Free cost query using metadata.get_cost; uses ``target.code_spans`` when targets are provided."""
        now = now_ns()
        schema = self._schema_for(kind, timeframe)
        stop = min(end, now)
        if schema is None or stop <= start or start >= now or (not symbols and not targets):
            return 0.0
        headers = await self._auth_headers()
        if targets:
            by_span: dict[tuple[int, int], list[str]] = {}
            for target in targets:
                for code, span_start, span_end in target.code_spans(start, stop):
                    begin = span_start - span_start % (86400 * NS) if (kind == "bars" and timeframe == "1d") else span_start
                    by_span.setdefault((begin, span_end), []).append(code)
            total = 0.0
            for (begin, span_end), codes in by_span.items():
                total += await self._query_cost(headers, schema, list(dict.fromkeys(codes)), begin, span_end)
            return total
        begin = start - start % (86400 * NS) if (kind == "bars" and timeframe == "1d") else start
        return await self._query_cost(headers, schema, symbols, begin, stop)

    async def describe(self, source_id: str) -> dict:
        dataset = self._dataset()
        since = _DATASETS[dataset]
        scope = {"markets": ["US"], "assetClasses": ["equity", "fund"]}
        # EQUS.SUMMARY is consolidated daily only (never 1s / intraday / trades / order_book).
        periods = [(tf, since, 10000) for tf in (("1d",) if dataset == "EQUS.SUMMARY" else ("1s", "1m", "1d"))]
        rows = [row(scope, "bars", periods)]
        if dataset != "EQUS.SUMMARY":
            rows.append(row(scope, "trades", [("1m", since, 100000)]))
            rows.append(row(scope, "order_book", [("1m", since, 1440)]))
        return coverage(rows, concurrency=2, rpm=self.rpm, plan=dataset)

    async def history(self, source_id: str, target, kind: str, timeframe: str | None, price_basis: str,
                      start: int, end: int,
                      archive: tuple[str, int] | None = None,
                      *, billing: BillingPolicy = FREE_BILLING) -> History:
        if not billing.is_paid:
            raise MarketError(
                "payment_required",
                t("Databento historical data is billed per request; estimate cost and fetch with billing='paid'"),
                source_id=self.id,
                status=402,
                remedy=build_payment_required_remedy(
                    instrument=target.instrument,
                    kind=kind,
                    timeframe=timeframe,
                    price_basis=price_basis,
                    start=start,
                    end=end,
                    source_id=self.id,
                ),
            )
        schema = self._schema_for(kind, timeframe)
        if schema is None:
            raise MarketError("unsupported", t("{Source} doesn't provide {kind}", Source=self.descriptor["name"], kind=t(kind.replace("_", " "))), source_id=self.id)
        headers = await self._auth_headers()
        stop = min(end, now_ns())
        if stop <= start:
            return empty_history("source_has_none")

        if kind in ("trades", "order_book"):
            return await self._history_microstructure(target, kind, schema, headers, start, stop)
        return await self._history_bars(target, timeframe, schema, headers, start, stop)

    async def _history_microstructure(
        self, target, kind: str, schema: str, headers: dict[str, str], start: int, stop: int
    ) -> History:
        chunk_ns = _TRADES_CHUNK_NS if kind == "trades" else _BOOK_CHUNK_NS
        chunk_end = min(stop, start + chunk_ns)
        nxt_out = chunk_end if chunk_end < stop else None
        collected_micro: list[dict[str, np.ndarray]] = []
        for code, span_start, span_end in target.code_spans(start, chunk_end):
            params = {
                "dataset": self._dataset(),
                "schema": schema,
                "symbols": code,
                "stype_in": "raw_symbol",
                "start": _iso(span_start),
                "end": _iso(span_end),
                "encoding": "json",
                "pretty_px": "true",
                "pretty_ts": "true",
            }
            body = await self.request(self.egress.bytes, self.history_url, method="POST", data=params,
                                      headers=headers, timeout=180)
            try:
                parser = parse_databento_trades_jsonl if kind == "trades" else parse_databento_mbp10_jsonl
                part = await in_worker(parser, body)
            except (json.JSONDecodeError, ValueError, KeyError, TypeError) as exc:
                raise MarketError(
                    "source_unavailable",
                    t("Databento returned unreadable data"),
                    source_id=self.id,
                ) from exc
            if len(part["time"]) == 0:
                continue
            mask = (part["time"] >= span_start) & (part["time"] < span_end)
            if mask.any():
                collected_micro.append({k: v[mask] for k, v in part.items()})
        if not collected_micro:
            return History({}, next=nxt_out, empty_reason=None if nxt_out is not None else "source_has_none")
        merged: dict[str, np.ndarray] = {
            k: np.concatenate([p[k] for p in collected_micro]) for k in collected_micro[0]
        }
        order = np.argsort(merged["time"], kind="mergesort")
        merged = {k: v[order] for k, v in merged.items()}
        mask = (merged["time"] >= start) & (merged["time"] < chunk_end)
        if not mask.any():
            return History({}, next=nxt_out, empty_reason=None if nxt_out is not None else "source_has_none")
        return History({k: v[mask] for k, v in merged.items()}, next=nxt_out)

    async def _history_bars(
        self, target, timeframe: str | None, schema: str, headers: dict[str, str], start: int, stop: int
    ) -> History:
        # Daily records are stamped at UTC midnight, before the local-midnight series key.
        chunk_ns = _BAR_CHUNK_NS.get(timeframe or "1m", DAY_NS)
        chunk_end = min(stop, start + chunk_ns)
        nxt_out = chunk_end if chunk_end < stop else None
        calendar = target.instrument["calendarId"]
        collected: list[bars.Columns] = []
        for code, span_start, span_end in target.code_spans(start, chunk_end):
            begin = span_start - span_start % (86400 * NS) if timeframe == "1d" else span_start
            params = {"dataset": self._dataset(), "schema": schema, "symbols": code,
                      "stype_in": "raw_symbol", "start": _iso(begin), "end": _iso(span_end), "encoding": "json",
                      "pretty_px": "true", "pretty_ts": "true"}
            body = await self.request(self.egress.bytes, self.history_url, method="POST", data=params,
                                      headers=headers, timeout=120)
            try:
                part = await in_worker(_parse_ohlcv_jsonl, body, calendar, timeframe)
            except (json.JSONDecodeError, ValueError, KeyError, TypeError) as exc:
                raise MarketError(
                    "source_unavailable",
                    t("Databento returned unreadable data"),
                    source_id=self.id,
                ) from exc
            if not bars.length(part):
                continue
            collected.append(bars.window(part, span_start, span_end))
        columns = bars.empty()
        for part in collected:
            columns = bars.merge(columns, part) if bars.length(columns) else part
        columns = bars.window(columns, start, chunk_end)
        history = History(columns, next=nxt_out)
        if not bars.length(columns) and nxt_out is None:
            history.empty_reason = "source_has_none"
        return history


def _parse_ohlcv_jsonl(body: bytes, calendar: str, timeframe: str | None) -> bars.Columns:
    parts_t: list[np.ndarray] = []
    parts_v: dict[str, list[np.ndarray]] = {k: [] for k in ("open", "high", "low", "close", "volume")}
    buf_t: list[int] = []
    buf_v: dict[str, list[float]] = {k: [] for k in parts_v}

    def _flush() -> None:
        if not buf_t:
            return
        parts_t.append(np.asarray(buf_t, dtype=np.int64))
        for k in parts_v:
            parts_v[k].append(np.asarray(buf_v[k], dtype=np.float64))
            buf_v[k].clear()
        buf_t.clear()

    for raw_line in io.BytesIO(body):
        line = raw_line.strip()
        if not line:
            continue
        item = json.loads(line)
        buf_t.append(_ns(item["hd"]["ts_event"]))
        for k in buf_v:
            buf_v[k].append(float(item[k]))
        if len(buf_t) >= _BATCH_ROWS:
            _flush()
    _flush()
    if not parts_t:
        return bars.empty()
    times = parts_t[0] if len(parts_t) == 1 else np.concatenate(parts_t)
    values = {
        name: (arrs[0] if len(arrs) == 1 else np.concatenate(arrs))
        for name, arrs in parts_v.items()
    }
    if timeframe == "1d":
        days = times.astype("datetime64[ns]").astype("datetime64[D]")
        opens, closes = calendars.daily_times(calendar, days)
        return bars.sort_unique({"time": opens, "close_time": closes, **values})
    valid, slot_opens, slot_closes = calendars.bar_slots(calendar, timeframe or "1m", times)
    if not len(slot_opens):
        return bars.empty()
    v_idx = np.flatnonzero(valid)
    aligned = slot_opens == times[v_idx]
    keep_idx = v_idx[aligned]
    if not len(keep_idx):
        return bars.empty()
    columns = {
        "time": times[keep_idx],
        "close_time": slot_closes[aligned],
        **{name: array[keep_idx] for name, array in values.items()},
    }
    columns = bars.sort_unique(columns)
    return bars.take(columns, columns["close_time"] <= now_ns())


def _iso(moment: int) -> str:
    return datetime.fromtimestamp(moment // NS, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ns(text) -> int:
    if isinstance(text, (int, float)) or str(text).isdigit():
        return int(text)
    value = str(text).replace("Z", "")
    whole, _dot, fraction = value.partition(".")
    seconds = int(datetime.fromisoformat(whole).replace(tzinfo=UTC).timestamp())
    return seconds * NS + int((fraction + "000000000")[:9])
