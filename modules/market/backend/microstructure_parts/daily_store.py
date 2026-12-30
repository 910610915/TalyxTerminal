"""Daily-partitioned high-frequency storage helpers under the unified ``SeriesStore`` layout.

All ``trades`` and ``order_book`` data lives under ``SeriesStore``'s canonical ``SeriesKey`` +
``pointer.json`` layout using the ``"day"`` (``YYYY-MM-DD``) partition unit. This module provides:
- Trade column canonicalization with ``trade_id`` preservation and dedupe.
- Throttled order-book snapshot buffering so 10-100Hz WS feeds flush once per minute rollover
  (or periodic interval) instead of rewriting Parquet on every frame.
- Idempotent monthly (``YYYY-MM``) to daily (``YYYY-MM-DD``) part migration safe against mixed
  v6/v7 states (such as importing an older v6 Profile backup into an existing v7 ``data/series/``).
"""

from __future__ import annotations

import json
import threading
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
from talyx_sdk.atomic import read_text_shared, write_json_atomic

from .. import bars
from ..common import NS, iso_of_ns, now_ns
from ..microstructure_calc import bin_order_book
from ..store import (
    SeriesKey,
    SeriesStore,
    _dedupe_ticks,
    _merge_ticks,
    is_tick_series,
    partition_label,
    partition_of,
)

DAILY_CAPABILITIES = frozenset({"trades", "quotes", "order_book"})
TRADE_FLUSH_ROWS = 2000
TRADE_FLUSH_INTERVAL_S = 5.0
ORDERBOOK_FLUSH_INTERVAL_S = 15.0
EXCHANGE_SPAN_FLUSH_INTERVAL_S = 60.0
_EXCHANGE_SPANS_LOCK = threading.Lock()


def is_daily_label(label: str) -> bool:
    return len(label) == 10 and label[4] == "-" and label[7] == "-"


def is_monthly_label(label: str) -> bool:
    return len(label) == 7 and label[4] == "-"


def normalize_trade_columns(trades: dict[str, np.ndarray]) -> dict[str, np.ndarray]:
    """Canonicalize trade arrays and preserve ``trade_id`` as an object/string column when present."""
    normalized: dict[str, np.ndarray] = {
        "time": np.asarray(trades["time"], dtype=np.int64),
        "price": np.asarray(trades["price"], dtype=np.float64),
        "size": np.asarray(trades["size"], dtype=np.float64),
        "side": np.asarray(trades["side"], dtype=np.int8),
    }
    raw_ids = trades.get("trade_id")
    if raw_ids is None:
        raw_ids = trades.get("id")
    if raw_ids is not None:
        arr = np.asarray(raw_ids)
        normalized["trade_id"] = np.asarray(
            ["" if x is None else str(x) for x in arr.tolist()],
            dtype=object,
        )
    return normalized


def write_daily_trades(
    store: SeriesStore,
    key: SeriesKey,
    trades: dict[str, np.ndarray],
    *,
    source: str,
    fetched: Sequence[tuple[int, int]] = (),
    revision: int | None = None,
) -> dict[str, Any]:
    """Write trades into daily-partitioned ``SeriesStore`` preserving ``trade_id`` and spans."""
    normalized = normalize_trade_columns(trades)
    return store.write(key, normalized, fetched=fetched, source=source, revision=revision)


def write_daily_order_book_batch(
    store: SeriesStore,
    key: SeriesKey,
    buckets: dict[int, str],
    *,
    source: str,
) -> dict[str, Any] | None:
    """Persist one or more 1-minute binned order-book snapshots in a single daily-partition write."""
    if not buckets:
        return None
    ordered_ts = sorted(buckets)
    cols: bars.Columns = {
        "time": np.asarray(ordered_ts, dtype=np.int64),
        "levels": np.asarray([buckets[t] for t in ordered_ts], dtype=object),
    }
    fetched = [(t, t + 60 * NS) for t in ordered_ts]
    return store.write(key, cols, fetched=fetched, source=source)


@dataclass
class OrderBookThrottleBuffer:
    """Coalesces high-frequency WS order-book frames into 1-minute buckets before disk flush."""

    flush_interval_s: float = ORDERBOOK_FLUSH_INTERVAL_S
    pending: dict[int, str] = field(default_factory=dict)
    active_bucket: int | None = None
    last_flush_mono: float = 0.0
    last_event_ts: int | None = None

    def update(self, ts_ns: int, bids: list, asks: list, price_step: float, now_mono: float) -> bool:
        """Record latest frame for ``ts_ns``'s minute bucket; returns True when ready to flush."""
        bucket = ts_ns - (ts_ns % (60 * NS))
        binned = bin_order_book(bids, asks, price_step)
        payload = json.dumps(binned, separators=(",", ":"))
        rolled = self.active_bucket is not None and bucket != self.active_bucket
        self.pending[bucket] = payload
        self.active_bucket = bucket
        self.last_event_ts = ts_ns
        if rolled:
            return True
        if self.last_flush_mono <= 0.0:
            self.last_flush_mono = now_mono
            return True
        return (now_mono - self.last_flush_mono) >= self.flush_interval_s

    def drain(self, now_mono: float) -> dict[int, str]:
        if not self.pending:
            return {}
        out = dict(self.pending)
        self.pending.clear()
        self.last_flush_mono = now_mono
        return out


def merge_raw_spans(spans: Sequence[tuple[int, int]]) -> list[tuple[int, int]]:
    """Sort and coalesce overlapping or adjacent half-open ``[start, end)`` nanosecond spans."""
    cleaned = sorted((int(a), int(b)) for a, b in spans if int(b) > int(a))
    if not cleaned:
        return []
    merged: list[tuple[int, int]] = [cleaned[0]]
    for a, b in cleaned[1:]:
        prev_a, prev_b = merged[-1]
        if a <= prev_b:
            merged[-1] = (prev_a, max(prev_b, b))
        else:
            merged.append((a, b))
    return merged


def clip_spans(
    spans: Sequence[tuple[int, int]],
    *,
    lo: int | None = None,
    hi: int | None = None,
) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for a, b in spans:
        a_c = max(int(a), lo) if lo is not None else int(a)
        b_c = min(int(b), hi) if hi is not None else int(b)
        if b_c > a_c:
            out.append((a_c, b_c))
    return merge_raw_spans(out)


_MARGIN_SEPARATED_VENUES = frozenset({"binance", "gate"})


def _normalize_mt(market_type: str) -> str:
    low = str(market_type or "swap").strip().lower()
    if low in ("perpetual", "perp"):
        return "swap"
    if low == "futures":
        return "future"
    if low in ("swap_cm", "coinm", "cm", "inverse", "swap_btc"):
        return "swap_inverse"
    if low in ("swap_um", "usdm", "um", "linear", "swap_usdt"):
        return "swap_linear"
    if low == "future_cm":
        return "future_inverse"
    if low == "future_um":
        return "future_linear"
    return low


def normalize_exchange_market_type(
    venue_id: str,
    market_type: str,
    *,
    orientation: str | None = None,
) -> str:
    """Canonical exchange-wide recording ``marketType`` key.

    Margin-separated venues (Binance, Gate) strictly distinguish ``swap_linear`` vs ``swap_inverse``
    so USDT-M spans never bleed into COIN-M contracts; unified venues (OKX) use ``swap``.
    """
    venue = str(venue_id or "").strip().lower()
    mt = _normalize_mt(market_type)
    orient = str(orientation or "").strip().lower()
    if orient in ("linear", "inverse") and mt in ("swap", "future"):
        return f"{mt}_{orient}"
    if venue in _MARGIN_SEPARATED_VENUES and mt == "swap":
        return "swap_linear"
    return mt


def exchange_spans_path(
    root: Path,
    venue_id: str,
    market_type: str,
    *,
    orientation: str | None = None,
) -> Path:
    venue = str(venue_id or "").strip().lower()
    mt = normalize_exchange_market_type(venue, market_type, orientation=orientation)
    return Path(root) / "recordings" / "exchange_spans" / f"{venue}_{mt}.json"


def advance_exchange_span(
    root: Path,
    venue_id: str,
    market_type: str,
    start_ns: int,
    end_ns: int,
    *,
    orientation: str | None = None,
) -> list[tuple[int, int]]:
    """Atomically advance the single-file venue-level coverage span ledger by ``[start_ns, end_ns)``."""
    venue = str(venue_id or "").strip().lower()
    mt = normalize_exchange_market_type(venue, market_type, orientation=orientation)
    if end_ns <= start_ns:
        return read_exchange_spans(root, venue, mt)
    path = exchange_spans_path(root, venue, mt)
    with _EXCHANGE_SPANS_LOCK:
        existing: list[tuple[int, int]] = []
        if path.is_file():
            raw_text: str | None = None
            try:
                raw_text = read_text_shared(path, encoding="utf-8")
            except OSError:
                raw_text = None
            if raw_text is not None:
                try:
                    raw = json.loads(raw_text)
                    if isinstance(raw, dict) and isinstance(raw.get("spans"), list):
                        for item in raw["spans"]:
                            if isinstance(item, (list, tuple)) and len(item) >= 2:
                                existing.append((int(item[0]), int(item[1])))
                except (ValueError, TypeError):
                    existing = []
        merged = merge_raw_spans([*existing, (int(start_ns), int(end_ns))])
        payload = {
            "venueId": venue,
            "marketType": mt,
            "spans": [[a, b] for a, b in merged],
            "updatedAt": iso_of_ns(now_ns()),
        }
        write_json_atomic(path, payload)
        return merged


def infer_contract_orientation(instrument: dict[str, Any] | None) -> str | None:
    """Resolve ``linear`` / ``inverse`` orientation without blindly defaulting unknown records."""
    if not isinstance(instrument, dict):
        return None
    raw = str(instrument.get("contractOrientation") or "").strip().lower()
    if raw in ("linear", "inverse"):
        return raw
    settle = str(instrument.get("settle") or "").strip().upper()
    quote = str(instrument.get("quote") or "").strip().upper()
    base = str(instrument.get("base") or "").strip().upper()
    sym = str(instrument.get("symbol") or instrument.get("name") or "").strip().upper()
    native = str(instrument.get("nativeId") or "").strip().upper()
    if settle in ("USDT", "USDC", "BUSD", "USD_S"):
        return "linear"
    if settle and base and settle == base:
        return "inverse"
    if sym.endswith((":USDT", ":USDC", ":BUSD", "/USDT", "/USDC", "/BUSD")):
        return "linear"
    if "/USD:" in sym and not sym.endswith(":USDT") and not sym.endswith(":USDC"):
        return "inverse"
    if sym.endswith("/USD") and ":" not in sym:
        return "inverse"
    if native.endswith("_PERP") or (native.endswith("USD") and not native.endswith(("USDT", "USDC", "BUSD"))):
        return "inverse"
    if quote in ("USDT", "USDC", "BUSD"):
        return "linear"
    ccy = str(instrument.get("ccy") or "").strip().upper()
    if ccy in ("USDT", "USDC", "BUSD"):
        return "linear"
    if ccy == "USD" and ":USD" not in sym:
        return "inverse"
    return None


def read_exchange_spans(
    root: Path,
    venue_id: str,
    market_type: str,
    *,
    orientation: str | None = None,
    listed_from: int | str | None = None,
) -> list[tuple[int, int]]:
    """Read merged venue-level recording spans, scoped strictly by margin orientation and clipped to ``listed_from``."""
    venue = str(venue_id or "").strip().lower()
    raw_mt = _normalize_mt(market_type)
    orient = str(orientation or "").strip().lower()
    if raw_mt.endswith(("_linear", "_inverse")):
        candidates = [raw_mt]
    elif venue in _MARGIN_SEPARATED_VENUES:
        if orient not in ("linear", "inverse"):
            # Never guess swap_linear when orientation is unknown on margin-separated venues (MK-H8).
            return []
        candidates = [normalize_exchange_market_type(venue, raw_mt, orientation=orient)]
    elif orient in ("linear", "inverse") and raw_mt in ("swap", "future"):
        candidates = [f"{raw_mt}_{orient}", raw_mt]
    else:
        candidates = [raw_mt]
    collected: list[tuple[int, int]] = []
    with _EXCHANGE_SPANS_LOCK:
        for cand_mt in candidates:
            path = Path(root) / "recordings" / "exchange_spans" / f"{venue}_{cand_mt}.json"
            if not path.is_file():
                continue
            try:
                raw = json.loads(read_text_shared(path, encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(raw, dict) or not isinstance(raw.get("spans"), list):
                continue
            for item in raw["spans"]:
                if isinstance(item, (list, tuple)) and len(item) >= 2:
                    try:
                        collected.append((int(item[0]), int(item[1])))
                    except (TypeError, ValueError):
                        continue
    merged = merge_raw_spans(collected)
    if listed_from is not None and str(listed_from).strip():
        try:
            lf = int(listed_from)
            merged = clip_spans(merged, lo=lf)
        except (TypeError, ValueError):
            pass
    return merged


def liquidation_tick_key(instrument: dict[str, Any], environment: str = "production") -> SeriesKey:
    cal = str(instrument.get("calendarId") or "24_7").strip().upper()
    scope = "continuous" if cal in ("24_7", "FX_24_5") else "regular"
    return SeriesKey(instrument["instrumentId"], "liquidations", "last", scope, None, None, environment)


def tick_covered_spans(
    market,
    instrument: dict[str, Any],
    *,
    environment: str = "production",
    start: int | None = None,
    end: int | None = None,
) -> list[tuple[int, int]]:
    """Union contract tick liquidation ``have`` spans with venue-level ``exchange_spans`` clipped to ``listedFrom``.

    Strictly excludes ``none`` spans (``source_has_none``) so unmapped or out-of-retention ranges are
    never misrepresented as covered zero-liquidation windows (MK-C1).
    """
    spans: list[tuple[int, int]] = []
    key = liquidation_tick_key(instrument, environment)
    store = getattr(market, "store", None) or getattr(getattr(market, "data", None), "store", None)
    ptr = store.pointer(key) if store is not None else None
    if ptr:
        for item in ptr.get("spans") or ():
            if len(item) >= 3 and item[2] == "have":
                spans.append((int(item[0]), int(item[1])))
    if environment == "production" and getattr(market, "root", None) is not None:
        venue = str(instrument.get("venueId") or "")
        mt = str(instrument.get("marketType") or "")
        if venue and mt:
            orient = infer_contract_orientation(instrument)
            ex_spans = read_exchange_spans(
                market.root,
                venue,
                mt,
                orientation=orient,
                listed_from=instrument.get("listedFrom"),
            )
            spans.extend(ex_spans)
    return clip_spans(spans, lo=start, hi=end)


def write_daily_liquidations(
    store: SeriesStore,
    key: SeriesKey,
    liquidations: dict[str, np.ndarray],
    *,
    source: str,
    fetched: Sequence[tuple[int, int]] = (),
    revision: int | None = None,
) -> dict[str, Any]:
    """Write tick liquidations into daily-partitioned ``SeriesStore`` with eventId dedupe."""
    return store.write(key, liquidations, fetched=fetched, source=source, revision=revision)


def migrate_monthly_to_daily(store: SeriesStore) -> dict[str, int]:
    """Idempotently split legacy ``YYYY-MM`` parts of ``trades``/``order_book`` into ``YYYY-MM-DD`` parts.

    Safe to re-run and safe on mixed monthly+daily directories (e.g. importing a v6 Profile backup
    into an already-v7 ``data/series/`` directory).
    """
    stats = {"series_migrated": 0, "series_skipped": 0, "parts_split": 0}
    for key in list(store.keys(environment=None)):
        if key.capability not in DAILY_CAPABILITIES:
            continue
        with store.lock(key):
            pointer = store.pointer(key)
            if pointer is None or not pointer.get("parts"):
                stats["series_skipped"] += 1
                continue
            parts: dict[str, str] = dict(pointer["parts"])
            monthly_labels = [label for label in parts if is_monthly_label(label)]
            if not monthly_labels:
                stats["series_skipped"] += 1
                continue

            directory = store.directory(key)
            new_parts: dict[str, str] = {
                label: name for label, name in parts.items() if not is_monthly_label(label)
            }
            part_hashes: dict[str, str] = dict(pointer.get("partHashes") or {})
            stale: list[str] = []
            stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S%f")
            part_seq = 0
            is_tick = is_tick_series(key.capability, key.timeframe)

            for m_label in sorted(monthly_labels):
                old_name = parts[m_label]
                old_path = directory / old_name
                if not old_path.is_file():
                    continue
                cols = store._read_part(old_path)
                stale.append(old_name)
                if not cols or not bars.length(cols):
                    stats["parts_split"] += 1
                    continue
                day_values = partition_of("day", cols["time"])
                for val in np.unique(day_values):
                    d_label = partition_label("day", int(val))
                    part = bars.take(cols, day_values == val)
                    if d_label in new_parts:
                        existing = store._read_part(directory / new_parts[d_label])
                        stale.append(new_parts[d_label])
                        part = (
                            _merge_ticks(existing, part, key.capability)
                            if is_tick
                            else bars.merge(existing, part)
                        )
                    else:
                        part = _dedupe_ticks(part, key.capability) if is_tick else bars.sort_unique(part)
                    part_seq += 1
                    new_name = f"{d_label}.{stamp}.{part_seq}.parquet"
                    part_hashes[new_name] = store._write_part(directory / new_name, part, compression_level=3)
                    new_parts[d_label] = new_name
                stats["parts_split"] += 1

            updated = json.loads(json.dumps(pointer))
            updated["parts"] = new_parts
            active_names = set(new_parts.values())
            pruned_hashes = {k: v for k, v in part_hashes.items() if k in active_names}
            if pruned_hashes:
                updated["partHashes"] = pruned_hashes
            updated["revision"] = int(updated.get("revision") or 0) + 1
            store._summarize(directory, updated)
            store._commit(key, directory, updated, stale)
            stats["series_migrated"] += 1
    return stats
