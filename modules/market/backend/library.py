"""The local data library: what Market has stored, per series or per dataset.

A dataset is one market or venue × data kind × period (or one imported dataset).
Used by ``read_coverage`` and the Market panel's private route, so both
give the same numbers.
"""

from __future__ import annotations

from functools import lru_cache

from vocabulary.identity import timeframe_nanoseconds

from . import calendars, capabilities, derived
from .common import DAY_NS, iso_of_ns, now_ns
from .data import kind_of
from .store import Spans


@lru_cache(maxsize=65536)
def time_text(calendar_id: str, timeframe: str | None, value: int | None) -> str | None:
    if value is None:
        return None
    step = timeframe_nanoseconds(timeframe) if timeframe else None
    if calendars.canonical(calendar_id) != calendars.CONTINUOUS and (step is None or step >= DAY_NS):
        return calendars.trading_day_iso(calendar_id, int(value))
    return iso_of_ns(int(value))


def series_rows(market, value: dict) -> list[dict]:
    """Every stored series as a row (``_record`` is its identity record, for callers that show more of it)."""
    now = now_ns()
    rows = []
    latest: dict[tuple[str, str, str | None], int] = {}   # the newest closed bar's open, once per calendar, period, source
    want_market = (value.get("market") or "").upper()
    want_venue = (value.get("venue") or "").lower()
    query = (value.get("query") or "").upper()
    want_tf = value.get("timeframe")
    want_kind = value.get("kind")
    want_status = value.get("status")
    entries: list[tuple] = []
    candidate_keys: list[tuple] = []
    for key in market.store.keys(environment=value.get("environment", "production")):
        if want_tf and want_tf != key.timeframe:
            continue
        kind = f"import:{key.import_id}" if key.import_id else key.capability
        if want_kind and want_kind not in (kind, key.capability):
            continue
        candidate_keys.append((key, kind))
    pointers = market.store.pointers_batch([key for key, _kind in candidate_keys])
    for key, kind in candidate_keys:
        pointer = pointers.get(key)
        if not pointer or not pointer.get("rows"):
            continue
        entries.append((key, kind, pointer))
    real_ids = [
        key.instrument_id
        for key, _kind, _ptr in entries
        if not derived.is_derived_storage_id(key.instrument_id)
    ]
    records = market.identity.records(real_ids) if real_ids else {}
    for key, kind, pointer in entries:
        asset_parsed = derived.parse_asset_storage_id(key.instrument_id)
        global_prov = derived.parse_global_storage_id(key.instrument_id)
        metric_label = (
            derived.metric_label_for(market, key.provider, key.key)
            if key.capability == "derived_value"
            else None
        )
        if asset_parsed is not None:
            asset_class, code = asset_parsed
            record: dict = {}
            venue = f"asset:{asset_class}"
            symbol = code
            calendar = "24_7"
        elif global_prov is not None:
            record = {}
            venue = "global"
            symbol = f"{key.provider or global_prov}:{key.key or ''}"
            calendar = "24_7"
        else:
            record = records.get(key.instrument_id) or {}
            venue = record.get("venueId", "?")
            symbol = record.get("symbol", key.instrument_id)
            calendar = record.get("calendarId", "24_7")
        if want_market and venue.upper() != want_market:
            continue
        if want_venue and venue.lower() != want_venue:
            continue
        if query:
            haystack = " ".join(
                part
                for part in (symbol, record.get("name"), key.provider, key.key, metric_label)
                if part
            ).upper()
            if query not in haystack:
                continue
        first, last = int(pointer["first"]), int(pointer["last"])
        # Match Panel._detail's end bound (last + 1) and exclude active unavailable spans
        # (e.g. today's unarchived exchange window) so unpublishable ranges are not counted as repairable gaps.
        waiting = [
            [int(a), int(b), "unavailable"]
            for a, b, retry, _prob in (pointer.get("unavailable") or ())
            if int(retry) > now
        ]
        held = sorted([*pointer["spans"], *waiting]) if waiting else pointer["spans"]
        gaps = Spans.missing(held, first, last + 1)
        if record.get("active") is False or record.get("delistedAt") or record.get("retiredAt"):
            status = "delisted"
        elif key.import_id:
            status = "current"
        elif key.capability == "derived_value":
            step = timeframe_nanoseconds(key.timeframe) if key.timeframe else None
            if step is not None:
                cutoff = market.data.last_closed_open(calendar, key.timeframe, now)
                status = "behind" if last < cutoff else "current"
            else:
                status = "current"
        else:
            period = (calendar, key.timeframe or "1d", pointer["source"])
            if record and period not in latest:
                # The newest bar published by the series' source (its publish cutoff), once per calendar, period, source.
                delay = market.data.publish_delay(pointer["source"], record, kind_of(key.capability), key.timeframe)
                latest[period] = market.data.last_closed_open(calendar, period[1], now - delay)
            status = "behind" if record and last < latest[period] else "current"
        if want_status and status != want_status:
            continue
        row_out = {
            "instrumentId": key.instrument_id, "symbol": symbol, "venue": venue, "kind": kind,
            "capability": key.capability, "sessionScope": key.session_scope,
            "timeframe": key.timeframe, "priceBasis": key.price_basis, "rows": int(pointer["rows"]), "first": time_text(calendar, key.timeframe, first),
            "last": time_text(calendar, key.timeframe, last), "gaps": len(gaps), "bytes": int(pointer["bytes"]),
            "source": pointer.get("source"), "status": status, "_first": first, "_last": last, "_record": record,
        }
        if key.capability == "derived_value":
            row_out["provider"] = key.provider
            row_out["key"] = key.key
            if metric_label is not None:
                row_out["metricLabel"] = metric_label
        rows.append(row_out)
    rows.sort(key=lambda r: (
        r["venue"],
        r["kind"],
        r.get("provider") or "",
        r.get("key") or "",
        (timeframe_nanoseconds(r["timeframe"]) or 0) if r["timeframe"] else 0,
        r["timeframe"] or "",
        r["symbol"],
    ))
    return rows


def dataset_rows(series: list[dict], *, market=None) -> list[dict]:
    groups: dict[tuple, dict] = {}
    sample_records: dict[tuple, tuple[dict | None, str]] = {}
    for row in series:
        key = (row["venue"], row["kind"], row["timeframe"], row.get("provider"), row.get("key"))
        group = groups.get(key)
        if group is None:
            group = groups[key] = {"dataset": row["venue"], "kind": row["kind"], "timeframe": row["timeframe"],
                                   "instruments": 0, "rows": 0, "first": None, "last": None, "fillableGaps": 0,
                                   "bytes": 0, "sources": [], "statuses": {}, "_first": None, "_last": None}
            sample_records[key] = (row.get("_record"), row.get("priceBasis") or "last")
            if row["kind"] == "derived_value":
                group["provider"] = row.get("provider")
                group["key"] = row.get("key")
                if row.get("metricLabel") is not None:
                    group["metricLabel"] = row["metricLabel"]
        group["instruments"] += 1
        group["rows"] += row["rows"]
        group["bytes"] += row["bytes"]
        group["fillableGaps"] += row["gaps"]
        if row["source"] and row["source"] not in group["sources"]:
            group["sources"].append(row["source"])
        group["statuses"][row["status"]] = group["statuses"].get(row["status"], 0) + 1
        if group["_first"] is None or row["_first"] < group["_first"]:
            group["_first"], group["first"] = row["_first"], row["first"]
        if group["_last"] is None or row["_last"] > group["_last"]:
            group["_last"], group["last"] = row["_last"], row["last"]
    if market is not None:
        for key, group in groups.items():
            sample_rec, price_basis = sample_records[key]
            group["eligibleSources"] = capabilities.eligible_sources_for_dataset(
                market, sample_rec, group["kind"], group["timeframe"], price_basis=price_basis,
            )
    return list(groups.values())


def library(market, value: dict) -> list[dict]:
    series = series_rows(market, value)
    return series if value.get("group") == "instrument" else dataset_rows(series, market=market)
