"""Local library views, paginated series rows, batched update plans, selections, and series detail."""

from __future__ import annotations

import copy
from typing import Any

import numpy as np
from talyx_sdk.i18n import t

from vocabulary.identity import timeframe_nanoseconds
from vocabulary.instruments import (
    MarketInstrument,
    MarketSeries,
    default_session_scope,
    derived_value_series,
    market_data_series,
    ohlcv_series,
)

from .. import bars, calendars, capabilities, derived, library
from ..common import MarketError, iso_of_ns, now_ns
from ..library import time_text
from ..routing import in_worker
from ..store import SeriesKey, Spans

LIBRARY_COLUMNS = (
    "instrumentId", "symbol", "venue", "kind", "timeframe", "priceBasis", "rows", "first", "last", "gaps", "bytes",
    "source", "status", "name", "delistedAt", "importId", "former", "provider", "key", "metricLabel",
    "capability", "sessionScope",
)
LIBRARY_PAGE = 2_000  # series a page: about 0.9 MB of rows, within the bridge's 2 MB frame
DENSITY_BINS = 120
SAMPLE_INSTRUMENTS_LIMIT = 200


def dataset_of(row: dict) -> str:
    """The dataset a library row belongs to: one market or venue × stored kind × period [× priceBasis], or one import."""
    if row["kind"].startswith("import:"):
        return row["kind"]
    if row["kind"] == "derived_value":
        return f"{row['venue']}|derived_value|{row.get('provider') or ''}|{row.get('key') or ''}|{row['timeframe'] or ''}"
    basis = row.get("priceBasis") or "last"
    suffix = f"|{basis}" if basis != "last" else ""
    return f"{row['venue']}|{row['kind']}|{row['timeframe'] or ''}{suffix}"


def _day(text: str) -> str:
    return text[:10]


def density(spans: list[tuple[str, str]], axis: tuple) -> list[float]:
    """The share of ``spans`` (first and last day) holding each of ``DENSITY_BINS`` slices of ``axis``, at its middle."""
    start, end = (value.astype("datetime64[ms]").astype(np.int64) for value in axis)
    firsts = np.sort(np.asarray([np.datetime64(first, "D") for first, _last in spans]).astype("datetime64[ms]").astype(np.int64))
    lasts = np.sort(np.asarray([np.datetime64(last, "D") for _first, last in spans]).astype("datetime64[ms]").astype(np.int64))
    middles = start + (end - start) / DENSITY_BINS * (np.arange(DENSITY_BINS) + .5)
    holding = np.searchsorted(firsts, middles, side="right") - np.searchsorted(lasts, middles, side="left")
    return [round(float(share), 3) for share in holding / len(spans)]


def period_cutoffs(market, periods: list[tuple[str, str | None, str | None, str, dict]], now: int) -> tuple[int, ...]:
    data = market.data
    from ..data import kind_of

    cutoffs = []
    for cal, tf, source, cap, sample_record in periods:
        delay = data.publish_delay(source, sample_record, kind_of(cap), tf)
        cutoffs.append(data.last_closed_open(cal, tf or "1d", now - delay))
    return tuple(cutoffs)


def library_view(panel) -> dict:
    """One row a dataset (``dataset_of``): what All data shows, the counts its drill-down and the Sources page
    read, and how many of its instruments have rows across the overview's time axis (``DENSITY_BINS`` slices
    from 1 January of the earliest year to today)."""
    market = panel.market
    now = now_ns()
    today = iso_of_ns(now)[:10]
    store_ver = market.store.version
    ident_rev = market.identity.revision
    imports_ver = market.write_data.imports.version
    sources_sig = tuple(
        (sid, market.registry.role(sid), bool(e.source.key_configured), bool(e.coverage))
        for sid, e in sorted(market.registry.entries.items())
    )
    with panel._library_cache_lock:
        cached = panel._library_cache
    if (
        cached is not None
        and cached["store_ver"] == store_ver
        and cached["ident_rev"] == ident_rev
        and cached["imports_ver"] == imports_ver
        and cached.get("sources_sig") == sources_sig
        and cached["today"] == today
        and period_cutoffs(market, cached["periods"], now) == cached["cutoffs"]
    ):
        return {
            "datasets": copy.deepcopy(cached["datasets"]),
            "imports": copy.deepcopy(cached["imports"]),
            "now": str(now),
        }

    series = library.series_rows(market, {})
    groups: dict[str, list[dict]] = {}
    period_samples: dict[tuple[str, str | None, str | None, str], dict] = {}
    for row in series:
        groups.setdefault(dataset_of(row), []).append(row)
        rec = row["_record"]
        if rec and not row["kind"].startswith("import:") and not (
            rec.get("active") is False or rec.get("delistedAt") or rec.get("retiredAt")
        ):
            pkey = (rec.get("calendarId", "24_7"), row["timeframe"], row["source"], row["kind"])
            period_samples.setdefault(pkey, rec)
    days = {id(row): (_day(row["first"]), _day(row["last"])) for row in series}
    start = np.datetime64(f"{min((first for first, _last in days.values()), default=today)[:4]}-01-01")
    axis = (start, np.datetime64(today))
    datasets = []
    for dataset_id, rows in groups.items():
        first, last = min(rows, key=lambda r: r["_first"]), max(rows, key=lambda r: r["_last"])
        statuses: dict[str, int] = {}
        held: dict[str, tuple[int, int]] = {}
        for row in rows:
            statuses[row["status"]] = statuses.get(row["status"], 0) + 1
            if row["source"]:
                count, size = held.get(row["source"], (0, 0))
                held[row["source"]] = (count + 1, size + row["bytes"])
        is_import = first["kind"].startswith("import:")
        chart_rows = [
            row for row in rows
            if not derived.is_derived_storage_id(row["instrumentId"])
            and (not is_import or (row.get("capability") or "ohlcv") == "ohlcv")
        ]
        sample_row = chart_rows[0] if (is_import and chart_rows) else first
        ds_item = {
            "id": dataset_id, "dataset": first["venue"], "kind": first["kind"],
            "capability": sample_row.get("capability") or ("ohlcv" if is_import else first["kind"]),
            "timeframe": sample_row["timeframe"],
            "priceBasis": sample_row.get("priceBasis") or "last",
            "sampleInstrumentId": None if derived.is_derived_storage_id(sample_row["instrumentId"]) else sample_row["instrumentId"],
            "importId": first["kind"][len("import:"):] if is_import else None,
            "instruments": len(rows), "rows": sum(row["rows"] for row in rows),
            "bytes": sum(row["bytes"] for row in rows), "fillableGaps": sum(row["gaps"] for row in rows),
            "first": first["first"], "last": last["last"],
            "sources": list(dict.fromkeys(row["source"] for row in rows if row["source"])),
            "eligibleSources": capabilities.eligible_sources_for_dataset(
                market,
                first.get("_record"),
                first["kind"],
                first["timeframe"],
                price_basis=first.get("priceBasis") or "last",
            ),
            "statuses": statuses, "held": [[source, count, size] for source, (count, size) in held.items()],
            "density": density([days[id(row)] for row in rows], axis),
        }
        if is_import and chart_rows:
            ordered_chart_rows = sorted(
                chart_rows,
                key=lambda r: (
                    ((r.get("_record") or {}).get("displaySymbol") or r["symbol"]).upper(),
                    (timeframe_nanoseconds(r["timeframe"]) or 0) if r["timeframe"] else 0,
                    r["timeframe"] or "",
                ),
            )
            sample_instruments: list[dict[str, Any]] = []
            seen_pairs: set[tuple[str, str | None]] = set()
            total_sample_instruments = 0
            for row in ordered_chart_rows:
                pair = (row["instrumentId"], row["timeframe"])
                if pair in seen_pairs:
                    continue
                seen_pairs.add(pair)
                total_sample_instruments += 1
                if len(sample_instruments) < SAMPLE_INSTRUMENTS_LIMIT:
                    rec = row.get("_record") or {}
                    sample_instruments.append({
                        "instrumentId": row["instrumentId"],
                        "symbol": row["symbol"],
                        "displaySymbol": rec.get("displaySymbol") or row["symbol"],
                        "timeframe": row["timeframe"],
                    })
            ds_item["sampleInstruments"] = sample_instruments
            if total_sample_instruments > SAMPLE_INSTRUMENTS_LIMIT:
                ds_item["sampleInstrumentsTruncated"] = True
        if first["kind"] == "derived_value":
            ds_item["provider"] = first.get("provider")
            ds_item["key"] = first.get("key")
            ds_item["metricLabel"] = first.get("metricLabel")
        datasets.append(ds_item)
    imports = [item for item in (market.write_data.imports.read(i) for i in market.write_data.imports.ids()) if item]
    periods = [(cal, tf, src, cap, rec) for (cal, tf, src, cap), rec in period_samples.items()]
    cutoffs = period_cutoffs(market, periods, now)
    if (
        market.store.version == store_ver
        and market.identity.revision == ident_rev
        and market.write_data.imports.version == imports_ver
    ):
        with panel._library_cache_lock:
            panel._library_cache = {
                "store_ver": store_ver,
                "ident_rev": ident_rev,
                "imports_ver": imports_ver,
                "sources_sig": sources_sig,
                "today": today,
                "periods": periods,
                "cutoffs": cutoffs,
                "datasets": copy.deepcopy(datasets),
                "imports": copy.deepcopy(imports),
            }
    return {"datasets": datasets, "imports": imports, "now": str(now)}


def library_rows(market, dataset: str | None, query: str, offset: int, *, page_size: int = LIBRARY_PAGE) -> dict:
    """One dataset's series (or those matching ``query``) as rows of LIBRARY_COLUMNS, ``page_size`` at a time."""
    identity = market.identity
    words = query.upper().split()
    candidates = [
        row for row in library.series_rows(market, {})
        if not dataset or dataset_of(row) == dataset
    ]
    v2_ids = [row["instrumentId"] for row in candidates if row["_record"].get("identityVersion") == 2]
    codes_by_id = identity.codes_map(v2_ids)
    rows = []
    for row in candidates:
        record = row["_record"]
        former = [item for item in codes_by_id.get(row["instrumentId"], ()) if item["code"] != row["symbol"]] \
            if record.get("identityVersion") == 2 else []
        text = " ".join([
            row["symbol"],
            record.get("name") or "",
            row.get("provider") or "",
            row.get("key") or "",
            row.get("metricLabel") or "",
            *(item["code"] for item in former),
        ]).upper()
        if not all(word in text for word in words):
            continue
        values = {
            **row,
            "name": record.get("name") or row.get("metricLabel"),
            "delistedAt": record.get("delistedAt"),
            "importId": row["kind"][len("import:"):] if row["kind"].startswith("import:") else None,
            "former": [{"code": item["code"], "until": item.get("until")} for item in former] or None,
        }
        rows.append([values.get(name) for name in LIBRARY_COLUMNS])
    page = rows[offset:offset + page_size]
    return {
        "series": {"columns": list(LIBRARY_COLUMNS), "rows": page},
        "next": offset + page_size if offset + page_size < len(rows) else None,
    }


def find_asset_contract(market, asset_class: str, code: str) -> dict | None:
    for cand in market.identity.search(code, asset_classes=[asset_class], limit=10):
        inst = cand.get("instrument")
        if inst and derived.normalize_asset_code(inst, asset_classes=[asset_class], assets=[code]) == (asset_class, code):
            return inst
    return None


def record_for_library_item(market, item: dict) -> dict:
    inst_id = item["instrumentId"]
    if item.get("kind") == "derived_value" or item.get("capability") == "derived_value":
        provider = item.get("provider")
        mkey = item.get("key")
        if derived.is_global_storage_id(inst_id) and provider and mkey:
            return derived.global_instrument_wire(provider, mkey)
        asset_parsed = derived.parse_asset_storage_id(inst_id)
        if asset_parsed is not None:
            ac, code = asset_parsed
            found = find_asset_contract(market, ac, code)
            if found is not None:
                return found
            return derived.synthetic_asset_instrument_wire(ac, code)
    return market.instrument_record({"instrumentId": inst_id})


def series_of(record: dict, row: dict) -> dict:
    """The series a library row stores, as callers name it (export, chart)."""
    model = MarketInstrument.from_wire(record)
    if row["kind"].startswith("import:"):
        cap = row.get("capability") or ("ohlcv" if row.get("timeframe") else "ohlcv")
        import_id = row["kind"][len("import:"):]
        if cap == "ohlcv":
            return MarketSeries(
                instrumentId=record["instrumentId"], capability="ohlcv", timeframe=row["timeframe"],
                sessionScope=row.get("sessionScope") or default_session_scope(model),
                adjustment="raw" if record.get("adjustmentEligible") else "not_applicable",
                importId=import_id,
            ).to_dict()
        return MarketSeries(
            instrumentId=record["instrumentId"], capability=cap, timeframe=None,
            sessionScope=row.get("sessionScope") or "continuous",
            adjustment="not_applicable",
            importId=import_id,
        ).to_dict()
    if row["kind"] == "ohlcv":
        return ohlcv_series(model, row["timeframe"] or "1d", price_basis=row["priceBasis"]).to_dict()
    if row["kind"] == "derived_value":
        return derived_value_series(model, row["provider"], row["key"], timeframe=row.get("timeframe")).to_dict()
    return market_data_series(model, row["kind"], timeframe=row["timeframe"]).to_dict()


def _source_supports_history_kind(
    market,
    record: dict | None,
    kind: str,
    timeframe: str | None,
    *,
    stored_source: str | None = None,
) -> bool:
    """True when at least one enabled usable source can historically fetch this kind for ``record``."""
    if kind == "order_book":
        return False
    if not record:
        return True
    lookup = "bars" if kind == "ohlcv" else kind
    tf = timeframe or ("1d" if lookup == "bars" else None)
    ranked = market.registry.rank(record, lookup, tf, history=True)
    if lookup in ("trades", "quotes"):
        for sid, cov_row in ranked:
            if stored_source and sid != stored_source:
                continue
            entry = market.registry.entries.get(sid)
            if entry is not None and not entry.source.supports_historical_download(sid, record, lookup):
                continue
            if entry is not None and (
                market.registry.is_usage_billed(entry) or market.registry.is_unkeyed_paid(entry)
            ):
                continue
            periods = cov_row.get("periods") or []
            if not periods:
                continue
            if lookup == "trades" and str(periods[0].get("depth") or "") == "P1D" and not periods[0].get("archives"):
                continue
            return True
        return False
    return bool(ranked)


def build_updates(market, value: dict) -> list[dict]:
    """Build per-(venue, source, kind, timeframe, priceBasis) update requests so manual Update all
    isolates each market/source batch and never aborts the whole batch on a single 402 or recording-only series."""
    wanted = set(value.get("datasets") or [])
    groups: dict[tuple, dict] = {}
    exact_requests: list[dict] = []
    for row in library.series_rows(market, {}):
        if row["kind"].startswith("import:") or (wanted and dataset_of(row) not in wanted):
            continue
        if row.get("status") == "delisted":
            continue
        rec = row.get("_record") or {}
        if row["kind"] == "derived_value":
            provider, mkey, tf = row.get("provider"), row.get("key"), row.get("timeframe")
            if not provider or not mkey:
                continue
            inst_id = row["instrumentId"]
            if derived.is_global_storage_id(inst_id):
                g_rec = derived.global_instrument_wire(provider, mkey)
                g_series = derived_value_series(
                    MarketInstrument.from_wire(g_rec), provider, mkey, timeframe=tf
                ).to_dict()
                exact_requests.append({
                    "series": [{"instrumentId": g_rec["instrumentId"], "series": g_series}],
                    "start": row["last"][:10],
                })
                continue
            if derived.is_asset_storage_id(inst_id):
                asset_parsed = derived.parse_asset_storage_id(inst_id)
                if asset_parsed is None:
                    continue
                ac, code = asset_parsed
                match = find_asset_contract(market, ac, code)
                if match is None:
                    continue
                inst_id = match["instrumentId"]
            gkey = (row["venue"], row.get("source") or "", "derived_value", tf, "last", provider, mkey)
            group = groups.setdefault(gkey, {"ids": [], "start": row["last"]})
            group["ids"].append(inst_id)
            group["start"] = min(group["start"], row["last"])
            continue
        # Skip live-recorded-only series (order_book, or trades/quotes without free historical archive on same source) unless explicitly named.
        if not wanted and row["kind"] in ("trades", "order_book", "quotes"):
            if not _source_supports_history_kind(
                market, rec, row["kind"], row["timeframe"], stored_source=row.get("source")
            ):
                continue
        price_basis = row.get("priceBasis") or "last"
        source_id = row.get("source") or ""
        gkey = (row["venue"], source_id, row["kind"], row["timeframe"], price_basis, None, None)
        group = groups.setdefault(gkey, {"ids": [], "start": row["last"]})
        group["ids"].append(row["instrumentId"])
        group["start"] = min(group["start"], row["last"])

    out = list(exact_requests)
    for (venue, source_id, kind, timeframe, price_basis, provider, mkey), group in groups.items():
        if kind == "ohlcv":
            item_kind: dict = {"kind": "bars", "timeframe": timeframe or "1d"}
            if price_basis != "last":
                item_kind["priceBasis"] = price_basis
        elif kind == "derived_value":
            item_kind = {"kind": "derived_value", "provider": provider, "key": mkey}
            if timeframe:
                item_kind["timeframe"] = timeframe
        else:
            item_kind = {"kind": kind}
        ids = list(dict.fromkeys(group["ids"]))
        for at in range(0, len(ids), 10_000):
            batch: dict[str, Any] = {
                "symbols": ids[at:at + 10_000],
                "data": [item_kind],
                "start": group["start"][:10],
            }
            if venue:
                batch["venue"] = venue
            if source_id:
                batch["source"] = source_id
            out.append(batch)
    return out


def build_selections(market, value: dict) -> list[dict]:
    out = []
    for item in value["series"]:
        record = record_for_library_item(market, item)
        import_id = item.get("importId")
        kind = f"import:{import_id}" if import_id else item["kind"]
        cap = item.get("capability")
        session_scope = item.get("sessionScope")
        if import_id and (cap is None or session_scope is None):
            stored = next(
                (
                    k for k in market.store.keys(record["instrumentId"])
                    if k.import_id == import_id and k.timeframe == item.get("timeframe")
                ),
                None,
            )
            if stored is not None:
                cap = cap or stored.capability
                session_scope = session_scope or stored.session_scope
        out.append({
            "instrument": record,
            "series": series_of(record, {
                "kind": kind,
                "capability": cap,
                "sessionScope": session_scope,
                "timeframe": item["timeframe"],
                "priceBasis": item["priceBasis"],
                "provider": item.get("provider"),
                "key": item.get("key"),
            }),
        })
    return out


async def build_detail(market, value: dict) -> dict:
    """One stored series: its record, stored spans and gaps, codes over time, actions and latest rows."""
    if "instrumentId" not in value:
        raise MarketError("not_found", t("No such instrument"))
    capability = value.get("capability", "ohlcv")
    raw_inst_id = value["instrumentId"]
    if capability == "derived_value" and derived.is_derived_storage_id(raw_inst_id):
        record = record_for_library_item(market, value)
        storage_inst_id = raw_inst_id
    else:
        record = market.instrument_record({"instrumentId": raw_inst_id})
        storage_inst_id = record["instrumentId"]
    default_scope = (
        "all"
        if capability == "derived_value"
        else "continuous"
        if capability in ("quotes", "trades", "order_book")
        else default_session_scope(MarketInstrument.from_wire(record))
    )
    key = SeriesKey(
        storage_inst_id,
        capability,
        value.get("priceBasis", "last"),
        value.get("sessionScope") or default_scope,
        value.get("timeframe"),
        value.get("importId"),
        provider=value.get("provider") if capability == "derived_value" else None,
        key=value.get("key") if capability == "derived_value" else None,
    )
    store = market.store
    pointer = store.pointer(key)
    if pointer is None and key.import_id and key.session_scope == "continuous":
        legacy_key = SeriesKey(
            storage_inst_id,
            capability,
            key.price_basis,
            "regular",
            key.timeframe,
            key.import_id,
        )
        legacy_pointer = store.pointer(legacy_key)
        if legacy_pointer is not None:
            key, pointer = legacy_key, legacy_pointer
    if pointer is None:
        raise MarketError("not_found", t("Nothing stored for this series"))
    calendar = record.get("calendarId", "24_7")
    first, last = pointer["first"], pointer["last"]
    gaps = []
    if first is not None:
        now = now_ns()
        end = int(last) + 1
        waiting = [item for item in pointer.get("unavailable", []) if int(item[2]) > now]
        held = pointer["spans"] + [[a, b, "waiting"] for a, b, _, _ in waiting]
        spans = [(a, b, "missing") for a, b in Spans.missing(sorted(held), int(first), end)]
        spans += [(a, b, "none") for a, b, state in pointer["spans"] if state == "none"]
        spans += [(a, b, "waiting") for a, b, _, _ in waiting]
        gaps = [
            {
                "from": time_text(calendar, key.timeframe, max(int(first), a)),
                "to": time_text(calendar, key.timeframe, min(end, b) - 1),
                "fillable": reason == "missing",
                "reason": reason,
            }
            for a, b, reason in sorted(spans)
            if b > int(first) and a < end
        ]
    rows = []
    row_columns: list[str] = []
    if value.get("beforeDate"):
        end_before = int(calendars.local_midnight(calendar, np.asarray([np.datetime64(str(value["beforeDate"])[:10], "D")]))[0])
    elif value.get("before"):
        end_before = int(value["before"])
    else:
        end_before = None
    limit = int(value.get("limit", 40))
    if key.capability == "ohlcv":
        model = MarketInstrument.from_wire(record)
        adjustment = value.get("adjustment") if record.get("adjustmentEligible") and not key.import_id else None
        if key.import_id:
            series = MarketSeries(
                instrumentId=record["instrumentId"], capability="ohlcv", timeframe=key.timeframe,
                priceBasis=key.price_basis, sessionScope=key.session_scope,
                adjustment="raw" if record.get("adjustmentEligible") else "not_applicable",
                importId=key.import_id,
            )
        else:
            series = ohlcv_series(model, key.timeframe or "1d", adjustment=adjustment or None, price_basis=key.price_basis)
        if adjustment == "split_dividend" and not key.import_id:
            try:
                plan = await in_worker(market.data.plan, record, series, None)
                await market.data.fill_reference_closes(plan, None, first, (int(last) + 1) if last is not None else None)
            except MarketError:
                pass
        page = await market.data.page(record, series, before=end_before, limit=limit, fill="none")
        columns = page["columns"]
        row_columns = [name for name in ("open", "high", "low", "close", "volume") if name in columns]
        for index in range(len(columns["time"])):
            rows.append({
                "time": time_text(calendar, key.timeframe, int(columns["time"][index])),
                **{name: columns[name][index] for name in row_columns},
            })
    else:
        raw = await in_worker(store.last_rows, key, end_before, limit)
        if raw and len(raw.get("time", ())):
            row_columns = [name for name in raw if name not in ("time", "close_time")]
            for index in range(len(raw["time"])):
                row_out: dict = {"time": time_text(calendar, key.timeframe, int(raw["time"][index]))}
                for name in row_columns:
                    val = raw[name][index]
                    if isinstance(val, (float, np.floating)) and (val != val):
                        row_out[name] = None
                    else:
                        row_out[name] = float(val) if isinstance(val, np.floating) else val.item() if hasattr(val, "item") else val
                rows.append(row_out)
    actions = []
    if record.get("adjustmentEligible") and not key.import_id:
        daily = SeriesKey(record["instrumentId"], "ohlcv", "last", key.session_scope, "1d")
        doc = market.actions.read(record["instrumentId"])
        if doc["rows"]:
            try:
                model = MarketInstrument.from_wire(record)
                div_series = ohlcv_series(model, "1d", adjustment="split_dividend", session_scope=key.session_scope)
                div_plan = await in_worker(market.data.plan, record, div_series, None)
                await market.data.fill_reference_closes(div_plan, None)
            except MarketError:
                pass
        try:
            times, ratios, dividends = await in_worker(market.actions.factors, record["instrumentId"], daily, calendar)
        except MarketError:
            times, ratios, dividends = await in_worker(market.actions.factors, record["instrumentId"], None, calendar)
        by_time: dict[int, list[dict]] = {}
        for row in doc["rows"]:
            if row["kind"] != "factor":
                by_time.setdefault(int(row["exDate"]), []).append(row)
        factor_by_ex: dict[int, float] = {}
        for ex, ratio, dividend in zip(times.tolist(), ratios.tolist(), dividends.tolist(), strict=True):
            factor_by_ex[ex] = factor_by_ex.get(ex, 1.0) * (dividend / ratio)
        for ex in sorted(set(by_time) | set(factor_by_ex)):
            events = by_time.get(ex, [])
            factor = factor_by_ex.get(ex)
            actions.append({
                "date": time_text(calendar, "1d", ex),
                "events": [
                    {
                        "kind": row["kind"], "ratio": row.get("ratio"), "amount": row.get("amount"),
                        "currency": row.get("currency") or record.get("currency"),
                    }
                    for row in events
                ],
                "factor": bars.decimal_text(np.asarray([factor]))[0] if factor is not None else "—",
            })
    codes = (
        market.identity.codes(record["instrumentId"])
        if record["identityVersion"] == 2
        and not derived.is_derived_storage_id(record["instrumentId"])
        and not derived.is_any_global_instrument(record)
        else []
    )
    return {
        "instrument": record, "source": pointer.get("source"), "rows": pointer.get("rows"),
        "bytes": pointer.get("bytes"), "first": time_text(calendar, key.timeframe, first),
        "last": time_text(calendar, key.timeframe, last), "gaps": gaps, "actions": actions,
        "codes": [
            {
                "code": item["code"],
                "from": iso_of_ns(int(item["from"]))[:10] if item.get("from") else None,
                "until": iso_of_ns(int(item["until"]))[:10] if item.get("until") else None,
                "name": item.get("name"),
            }
            for item in codes
        ],
        "columns": row_columns,
        "latest": rows,
    }
