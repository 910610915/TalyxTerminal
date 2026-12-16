"""The Market panel's private route (``market.panel``): what the panel shows and the user-only steps.

The library rows come from the same code as ``read_data(view=local)``, so both give the
same numbers. Folders the user names here may be anywhere on disk; a relative folder is
inside the workspace's folder.
"""

from __future__ import annotations

import asyncio
import copy
import json
import shutil
import threading
from typing import Any

import numpy as np
from talyx_sdk import i18n as sdk_i18n
from talyx_sdk.i18n import t

from vocabulary.instruments import (
    MarketInstrument,
    MarketSeries,
    derived_value_series,
    market_data_series,
    ohlcv_series,
)

from . import bars, calendars, derived, library
from .common import DAY_NS, MarketError, iso_of_ns, now_ns
from .home_rankings import HomeRankings
from .library import time_text
from .network import UI_LANGUAGE
from .routing import in_worker, period_start
from .store import SeriesKey, Spans

LIBRARY_COLUMNS = ("instrumentId", "symbol", "venue", "kind", "timeframe", "priceBasis", "rows", "first", "last", "gaps", "bytes",
                   "source", "status", "name", "delistedAt", "importId", "former", "provider", "key", "metricLabel")
LIBRARY_PAGE = 2_000  # series a page: about 0.9 MB of rows, within the bridge's 2 MB frame
DENSITY_BINS = 120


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


def _today() -> str:
    return iso_of_ns(now_ns())[:10]


def density(spans: list[tuple[str, str]], axis: tuple) -> list[float]:
    """The share of ``spans`` (first and last day) holding each of ``DENSITY_BINS`` slices of ``axis``, at its middle."""
    start, end = (value.astype("datetime64[ms]").astype(np.int64) for value in axis)
    firsts = np.sort(np.asarray([np.datetime64(first, "D") for first, _last in spans]).astype("datetime64[ms]").astype(np.int64))
    lasts = np.sort(np.asarray([np.datetime64(last, "D") for _first, last in spans]).astype("datetime64[ms]").astype(np.int64))
    middles = start + (end - start) / DENSITY_BINS * (np.arange(DENSITY_BINS) + .5)
    holding = np.searchsorted(firsts, middles, side="right") - np.searchsorted(lasts, middles, side="left")
    return [round(float(share), 3) for share in holding / len(spans)]


class Panel:
    def __init__(self, market):
        self.market = market
        self.home_rankings = HomeRankings(market)
        self._library_cache: dict[str, Any] | None = None
        self._library_cache_lock = threading.Lock()

    async def call(self, value: dict, workspace_id=None) -> dict:
        req_lang = value.get("language")
        lang_token = None
        if isinstance(req_lang, str) and req_lang in sdk_i18n.LANGUAGES:
            if req_lang != sdk_i18n.language():
                sdk_i18n.set_language(req_lang)
            lang_token = UI_LANGUAGE.set(req_lang)
        op = value["op"]
        handler = getattr(self, "_" + op, None)
        if handler is None:
            if lang_token is not None:
                UI_LANGUAGE.reset(lang_token)
            raise MarketError("invalid_input", t("Unknown panel operation {op}", op=op))
        try:
            return await handler(value, workspace_id)
        finally:
            if lang_token is not None:
                UI_LANGUAGE.reset(lang_token)

    # ── library ─────────────────────────────────────────────────────────────

    async def _home_gainers(self, value: dict, _ctx) -> dict:
        return await self.home_rankings.read(value.get("market"))

    async def _fund_sections(self, value: dict, _ctx) -> dict:
        """Use the same source, cache and visibility checks as individual stock details."""
        from .intelligence import A_SHARE, FLOWS, INCREASE_FEEDS, STOCK_RE, now_ms
        code = value.get("symbol")
        if (not isinstance(code, str) or not STOCK_RE.fullmatch(code)
                or not A_SHARE.fullmatch(code[-2:].lower()+code[:6])):
            raise MarketError("invalid_input", "请选择有效的 A 股代码")
        service = self.market.intelligence
        feeds = INCREASE_FEEDS if value.get("purchases") is True else FLOWS
        results = await asyncio.gather(*(service._refresh(code, k) for k in feeds), return_exceptions=True)
        issues = {k: "暂不可用" if isinstance(r, BaseException) else r for k, r in zip(feeds, results)}
        sections = await asyncio.to_thread(service._result, code, feeds, now_ms(), issues, False)
        return {"symbol": code, "sections": sections}

    async def _monitor(self, value: dict, _ctx) -> dict:
        return await self.market.monitor.request(value)

    async def _library(self, value: dict, _ctx) -> dict:
        # Thousands of rows each read their identity record and codes: off the event loop (the panel asks every
        # 2 s while a fetch runs, and on the loop that stalled live charts by up to half a second).
        if value.get("dataset") or value.get("query"):
            return await in_worker(self.library_rows, value.get("dataset"), value.get("query") or "",
                                   int(value.get("offset") or 0))
        return await in_worker(self.library_view)

    def _period_cutoffs(self, periods: list[tuple[str, str | None, str | None, str, dict]], now: int) -> tuple[int, ...]:
        data = self.market.data
        from .data import kind_of
        cutoffs = []
        for cal, tf, source, cap, sample_record in periods:
            delay = data.publish_delay(source, sample_record, kind_of(cap), tf)
            cutoffs.append(data.last_closed_open(cal, tf or "1d", now - delay))
        return tuple(cutoffs)

    def library_view(self) -> dict:
        """One row a dataset (``dataset_of``): what All data shows, the counts its drill-down and the Sources page
        read, and how many of its instruments have rows across the overview's time axis (``DENSITY_BINS`` slices
        from 1 January of the earliest year to today). A dataset's series come from ``library_rows``: the answer
        goes over the bridge (2 MB a frame) every 10 s while a fetch runs, and all series at once reached that
        frame at about ten thousand."""
        now = now_ns()
        today = iso_of_ns(now)[:10]
        store_ver = self.market.store.version
        ident_rev = self.market.identity.revision
        imports_ver = self.market.write_data.imports.version
        with self._library_cache_lock:
            cached = self._library_cache
        if (
            cached is not None
            and cached["store_ver"] == store_ver
            and cached["ident_rev"] == ident_rev
            and cached["imports_ver"] == imports_ver
            and cached["today"] == today
            and self._period_cutoffs(cached["periods"], now) == cached["cutoffs"]
        ):
            return {
                "datasets": copy.deepcopy(cached["datasets"]),
                "imports": copy.deepcopy(cached["imports"]),
                "now": str(now),
            }

        series = library.series_rows(self.market, {})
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
            statuses, held = {}, {}
            for row in rows:
                statuses[row["status"]] = statuses.get(row["status"], 0) + 1
                if row["source"]:
                    count, size = held.get(row["source"], (0, 0))
                    held[row["source"]] = (count + 1, size + row["bytes"])
            ds_item = {
                "id": dataset_id, "dataset": first["venue"], "kind": first["kind"], "timeframe": first["timeframe"],
                "priceBasis": first.get("priceBasis") or "last",
                "sampleInstrumentId": None if derived.is_derived_storage_id(first["instrumentId"]) else first["instrumentId"],
                "importId": first["kind"][len("import:"):] if first["kind"].startswith("import:") else None,
                "instruments": len(rows), "rows": sum(row["rows"] for row in rows),
                "bytes": sum(row["bytes"] for row in rows), "fillableGaps": sum(row["gaps"] for row in rows),
                "first": first["first"], "last": last["last"],
                "sources": list(dict.fromkeys(row["source"] for row in rows if row["source"])),
                "statuses": statuses, "held": [[source, count, size] for source, (count, size) in held.items()],
                "density": density([days[id(row)] for row in rows], axis)}
            if first["kind"] == "derived_value":
                ds_item["provider"] = first.get("provider")
                ds_item["key"] = first.get("key")
                ds_item["metricLabel"] = first.get("metricLabel")
            datasets.append(ds_item)
        imports = [item for item in (self.market.write_data.imports.read(i) for i in self.market.write_data.imports.ids()) if item]
        periods = [(cal, tf, src, cap, rec) for (cal, tf, src, cap), rec in period_samples.items()]
        cutoffs = self._period_cutoffs(periods, now)
        if (
            self.market.store.version == store_ver
            and self.market.identity.revision == ident_rev
            and self.market.write_data.imports.version == imports_ver
        ):
            with self._library_cache_lock:
                self._library_cache = {
                    "store_ver": store_ver,
                    "ident_rev": ident_rev,
                    "imports_ver": imports_ver,
                    "today": today,
                    "periods": periods,
                    "cutoffs": cutoffs,
                    "datasets": copy.deepcopy(datasets),
                    "imports": copy.deepcopy(imports),
                }
        return {"datasets": datasets, "imports": imports, "now": str(now)}

    def library_rows(self, dataset: str | None, query: str, offset: int) -> dict:
        """One dataset's series (or, without one, those whose code, former code or name holds every word of
        ``query``) as rows of LIBRARY_COLUMNS, ``LIBRARY_PAGE`` at a time from ``offset``; ``next`` is where the
        next page starts. Records and series ids for fetch and export come from ``selections``."""
        identity = self.market.identity
        words = query.upper().split()
        candidates = [
            row for row in library.series_rows(self.market, {})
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
            values = {**row, "name": record.get("name") or row.get("metricLabel"), "delistedAt": record.get("delistedAt"),
                      "importId": row["kind"][len("import:"):] if row["kind"].startswith("import:") else None,
                      "former": [{"code": item["code"], "until": item.get("until")} for item in former] or None}
            rows.append([values.get(name) for name in LIBRARY_COLUMNS])
        page = rows[offset:offset + LIBRARY_PAGE]
        return {"series": {"columns": list(LIBRARY_COLUMNS), "rows": page},
                "next": offset + LIBRARY_PAGE if offset + LIBRARY_PAGE < len(rows) else None}

    async def _updates(self, value: dict, _ctx) -> dict:
        """What Update fetches for whole datasets (all of them when none is named): per stored kind, timeframe
        and price basis, the instruments and the earliest latest-row date among them, so the fetch brings
        each series up to now without re-scanning old history."""
        def build():
            wanted = set(value.get("datasets") or [])
            groups: dict[tuple, dict] = {}
            exact_requests: list[dict] = []
            for row in library.series_rows(self.market, {}):
                if row["kind"].startswith("import:") or (wanted and dataset_of(row) not in wanted):
                    continue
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
                        match = self._find_asset_contract(ac, code)
                        if match is None:
                            continue
                        inst_id = match["instrumentId"]
                    gkey = ("derived_value", tf, "last", provider, mkey)
                    group = groups.setdefault(gkey, {"ids": [], "start": row["last"]})
                    group["ids"].append(inst_id)
                    group["start"] = min(group["start"], row["last"])
                    continue
                price_basis = row.get("priceBasis") or "last"
                group = groups.setdefault((row["kind"], row["timeframe"], price_basis, None, None),
                                          {"ids": [], "start": row["last"]})
                group["ids"].append(row["instrumentId"])
                group["start"] = min(group["start"], row["last"])
            # fetch takes at most 10,000 symbols a call
            out = list(exact_requests)
            for (kind, timeframe, price_basis, provider, mkey), group in groups.items():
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
                    out.append({"symbols": ids[at:at + 10_000], "data": [item_kind], "start": group["start"][:10]})
            return out
        return {"requests": await in_worker(build)}

    def _find_asset_contract(self, asset_class: str, code: str) -> dict | None:
        for cand in self.market.identity.search(code, asset_classes=[asset_class], limit=10):
            inst = cand.get("instrument")
            if inst and derived.normalize_asset_code(inst, asset_classes=[asset_class], assets=[code]) == (asset_class, code):
                return inst
        return None

    def _record_for_library_item(self, item: dict) -> dict:
        inst_id = item["instrumentId"]
        if item.get("kind") == "derived_value" or item.get("capability") == "derived_value":
            provider = item.get("provider")
            mkey = item.get("key")
            if derived.is_global_storage_id(inst_id) and provider and mkey:
                return derived.global_instrument_wire(provider, mkey)
            asset_parsed = derived.parse_asset_storage_id(inst_id)
            if asset_parsed is not None:
                ac, code = asset_parsed
                found = self._find_asset_contract(ac, code)
                if found is not None:
                    return found
                return derived.synthetic_asset_instrument_wire(ac, code)
        return self.market.instrument_record({"instrumentId": inst_id})

    async def _selections(self, value: dict, _ctx) -> dict:
        """The instrument records and series ids of library rows the user chose, as fetch and export take them."""
        def build():
            out = []
            for item in value["series"]:
                record = self._record_for_library_item(item)
                kind = f"import:{item['importId']}" if item.get("importId") else item["kind"]
                out.append({"instrument": record, "series": _series_of(record, {
                    "kind": kind,
                    "timeframe": item["timeframe"],
                    "priceBasis": item["priceBasis"],
                    "provider": item.get("provider"),
                    "key": item.get("key"),
                })})
            return out
        return {"selections": await in_worker(build)}

    async def _detail(self, value: dict, _ctx) -> dict:
        """One stored series: its record, stored spans and gaps, codes over time, actions and latest rows."""
        if "instrumentId" not in value:
            raise MarketError("not_found", t("No such instrument"))
        capability = value.get("capability", "ohlcv")
        raw_inst_id = value["instrumentId"]
        if capability == "derived_value" and derived.is_derived_storage_id(raw_inst_id):
            record = self._record_for_library_item(value)
            storage_inst_id = raw_inst_id
        else:
            record = self.market.instrument_record({"instrumentId": raw_inst_id})
            storage_inst_id = record["instrumentId"]
        key = SeriesKey(
            storage_inst_id,
            capability,
            value.get("priceBasis", "last"),
            "all" if capability == "derived_value" else value.get("sessionScope", "continuous" if record["identityVersion"] == 1 else "regular"),
            value.get("timeframe"),
            value.get("importId"),
            provider=value.get("provider") if capability == "derived_value" else None,
            key=value.get("key") if capability == "derived_value" else None,
        )
        store = self.market.store
        pointer = store.pointer(key)
        if pointer is None:
            raise MarketError("not_found", t("Nothing stored for this series"))
        calendar = record.get("calendarId", "24_7")
        first, last = pointer["first"], pointer["last"]
        gaps = []
        if first is not None:
            end = int(last) + 1
            waiting = pointer.get("unavailable", [])
            held = pointer["spans"] + [[a, b, "waiting"] for a, b, _, _ in waiting]
            spans = [(a, b, "missing") for a, b in Spans.missing(sorted(held), int(first), end)]
            spans += [(a, b, "none") for a, b, state in pointer["spans"] if state == "none"]
            spans += [(a, b, "waiting") for a, b, _, _ in waiting]
            gaps = [{"from": time_text(calendar, key.timeframe, max(int(first), a)),
                     "to": time_text(calendar, key.timeframe, min(end, b) - 1),
                     "fillable": reason == "missing", "reason": reason}
                    for a, b, reason in sorted(spans) if b > int(first) and a < end]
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
                series = MarketSeries(instrumentId=record["instrumentId"], capability="ohlcv", timeframe=key.timeframe,
                                      priceBasis=key.price_basis, sessionScope=key.session_scope,
                                      adjustment="raw" if record.get("adjustmentEligible") else "not_applicable",
                                      importId=key.import_id)
            else:
                series = ohlcv_series(model, key.timeframe or "1d", adjustment=adjustment or None,
                                      price_basis=key.price_basis)
            if adjustment == "split_dividend" and not key.import_id:
                try:
                    plan = await in_worker(self.market.data.plan, record, series, None)
                    await self.market.data.fill_reference_closes(plan, None, first, (int(last) + 1) if last is not None else None)
                except MarketError:
                    pass
            page = await self.market.data.page(record, series, before=end_before, limit=limit, fill="none")
            columns = page["columns"]
            row_columns = [name for name in ("open", "high", "low", "close", "volume") if name in columns]
            for index in range(len(columns["time"])):
                rows.append({"time": time_text(calendar, key.timeframe, int(columns["time"][index])),
                             **{name: columns[name][index] for name in row_columns}})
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
            doc = self.market.actions.read(record["instrumentId"])
            if doc["rows"]:
                # Fetch missing dividend reference closes on demand so Detail never crashes when only recent bars are stored.
                try:
                    model = MarketInstrument.from_wire(record)
                    div_series = ohlcv_series(model, "1d", adjustment="split_dividend", session_scope=key.session_scope)
                    div_plan = await in_worker(self.market.data.plan, record, div_series, None)
                    await self.market.data.fill_reference_closes(div_plan, None)
                except MarketError:
                    pass
            try:
                times, ratios, dividends = await in_worker(self.market.actions.factors, record["instrumentId"],
                                                           daily, calendar)
            except MarketError:
                # Degrade gracefully when offline or a historical dividend lacks a daily reference close.
                times, ratios, dividends = await in_worker(self.market.actions.factors, record["instrumentId"],
                                                           None, calendar)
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
                actions.append({"date": time_text(calendar, "1d", ex), "events": [
                    {"kind": row["kind"], "ratio": row.get("ratio"), "amount": row.get("amount"),
                     "currency": row.get("currency") or record.get("currency")} for row in events],
                    "factor": bars.decimal_text(np.asarray([factor]))[0] if factor is not None else "—"})
        codes = (
            self.market.identity.codes(record["instrumentId"])
            if record["identityVersion"] == 2
            and not derived.is_derived_storage_id(record["instrumentId"])
            and not derived.is_any_global_instrument(record)
            else []
        )
        return {"instrument": record, "source": pointer.get("source"), "rows": pointer.get("rows"),
                "bytes": pointer.get("bytes"), "first": time_text(calendar, key.timeframe, first),
                "last": time_text(calendar, key.timeframe, last), "gaps": gaps, "actions": actions,
                "codes": [{"code": item["code"], "from": iso_of_ns(int(item["from"]))[:10] if item.get("from") else None,
                           "until": iso_of_ns(int(item["until"]))[:10] if item.get("until") else None,
                           "name": item.get("name")} for item in codes],
                "columns": row_columns,
                "latest": rows}

    # ── sources ─────────────────────────────────────────────────────────────

    async def _sources(self, _value: dict, _ctx) -> dict:
        """read_source's list with what the panel needs to draw each row (key kind, local program, coverage, held, mt5)."""
        def held_counts() -> dict[str, int]:
            counts: dict[str, int] = {}
            for row in library.series_rows(self.market, {}):
                src = row.get("source")
                if src:
                    counts[src] = counts.get(src, 0) + 1
            return counts

        counts = await in_worker(held_counts)
        admin, out = self.market.admin, []
        for source_id in sorted(self.market.registry.entries):
            entry = self.market.registry.entry(source_id)
            details = admin.details(source_id)
            row = {
                **admin.row(source_id),
                "credentials": entry.descriptor["credentials"],
                "localGateway": bool(entry.descriptor.get("localGateway")),
                "usageBilled": bool(getattr(entry.source, "usage_billed", False)),
                "held": counts.get(source_id, 0),
                "coverage": _dedup_display_coverage(details["coverage"]["rows"]),
                "settings": details["settings"],
                "network": None if entry.descriptor.get("localGateway") else self.market.source_network_view(source_id),
                "lastTest": details["lastTest"],
            }
            if hasattr(entry.source, "cached_status"):
                row["mt5"] = await in_worker(entry.source.cached_status)
            out.append(row)

        def _sort_key(item: dict) -> tuple[int, int, str]:
            lt = item.get("lastTest") or {}
            tests = lt.get("tests") or []
            failed_test = any(tst.get("unreachable") or tst.get("failed") for tst in tests)
            broken = bool(
                item.get("problem")
                or item.get("state") in ("unreachable", "key_rejected", "unsubscribed")
                or failed_test
            )
            src = item.get("source") or {}
            return (0 if broken else 1, 0 if item.get("enabled") else 1, src.get("name") or src.get("sourceId") or "")

        out.sort(key=_sort_key)
        return {"sources": out, "selection": admin.selection()}

    async def _auto_update(self, _value: dict, _ctx) -> dict:
        return {"autoUpdate": await self.market.auto_update_enabled()}

    async def _recordings(self, _value: dict, _ctx) -> dict:
        return {"recordings": self.market.microstructure.list_recordings()}

    async def resolve_screen_matches(self, screen_id: str, workspace_id: str | None, *, limit: int = 1000) -> list[str]:
        """Run a saved screen with fill='none' and return its actual matched instrument IDs / canonical symbols."""
        if not workspace_id:
            return []
        sc = await in_worker(self.market.screens.get, workspace_id, screen_id)
        mode = sc.get("mode") or "formula"
        if mode == "draft":
            mode = "conditions" if sc.get("conditions") else "formula"
        res = await self.market.screener.run(
            {
                "screenId": screen_id,
                "mode": mode,
                "limit": min(max(int(limit), 1), 1000),
                "fill": "none",
            },
            workspace_id,
        )
        cols = [c["name"] for c in (res.get("columns") or [])]
        idx_id = cols.index("instrumentId") if "instrumentId" in cols else -1
        idx_sym = cols.index("symbol") if "symbol" in cols else -1
        idx_ven = cols.index("venueId") if "venueId" in cols else -1
        out: list[str] = []
        seen: set[str] = set()
        for row in res.get("rows") or []:
            raw_id = str(row[idx_id]) if 0 <= idx_id < len(row) and row[idx_id] is not None else ""
            raw_sym = str(row[idx_sym]) if 0 <= idx_sym < len(row) and row[idx_sym] is not None else ""
            raw_ven = str(row[idx_ven]) if 0 <= idx_ven < len(row) and row[idx_ven] is not None else ""
            token = ""
            if raw_id and not raw_id.startswith("live-"):
                token = raw_id
            elif raw_sym:
                token = f"{raw_ven}:{raw_sym}" if (raw_ven and raw_ven not in ("CN", "US", "HK") and ":" not in raw_sym) else raw_sym
            if token and token not in seen:
                seen.add(token)
                out.append(token)
        return out

    async def _resolve_screen_targets(self, value: dict, workspace_id) -> dict:
        screen_id = str(value.get("screenId") or "").strip()
        if not screen_id:
            raise MarketError("invalid_input", t("Give a screen id"))
        symbols = await self.resolve_screen_matches(screen_id, workspace_id, limit=1000)
        return {"screenId": screen_id, "symbols": symbols, "count": len(symbols)}

    async def _start_recording(self, value: dict, workspace_id) -> dict:
        kinds = [k for k in (value.get("kinds") or []) if k in ("trades", "order_book")]
        if not kinds:
            raise MarketError("invalid_input", t("Pick at least one kind to record"))
        symbols: list[str] = list(value.get("symbols") or [])
        if value.get("watchlistId") and workspace_id:
            wl = self.market.watchlists.get(workspace_id, value["watchlistId"])
            symbols.extend(
                member["instrument"]["instrumentId"]
                for section in wl["sections"]
                for member in section["members"]
            )
        if value.get("screenId") and workspace_id:
            matched = await self.resolve_screen_matches(str(value["screenId"]), workspace_id, limit=200)
            symbols.extend(matched)
        if value.get("indexSymbol"):
            idx_rec = await self.market.public.record(str(value["indexSymbol"]))
            doc = await in_worker(self.market.research.documents["members"].read, idx_rec["instrumentId"])
            for row in _active_member_rows(doc):
                iid = row.get("instrumentId") or (
                    await in_worker(self.market.identity.find_code, idx_rec["venueId"], str(row.get("code") or ""))
                )
                if iid:
                    symbols.append(iid)
        if value.get("market"):
            mkt_val = str(value["market"])
            scope_arg: dict = {"kind": "market"}
            if mkt_val.startswith("crypto:"):
                parts = mkt_val.split(":")
                scope_arg["market"] = "crypto"
                if len(parts) >= 2 and parts[1]:
                    scope_arg["venue"] = parts[1]
                if len(parts) >= 3 and parts[2]:
                    scope_arg["marketType"] = parts[2]
            elif mkt_val.lower() == "crypto":
                scope_arg["market"] = "crypto"
            else:
                scope_arg["market"] = mkt_val
            recs = await self.market.screener._resolve_scope(scope_arg, workspace_id)
            symbols.extend(r["instrumentId"] for r in recs[:200])
        if not symbols:
            raise MarketError("invalid_input", t("Pick at least one instrument to record"))
        started = []
        last_unsupported: MarketError | None = None
        for sym in list(dict.fromkeys(symbols))[:200]:
            record = await self.market.public.record(sym)
            for kind in kinds:
                if kind == "order_book" and record.get("venueId") == "CN":
                    continue
                try:
                    started.append(await self.market.microstructure.start_recording(record, kind))
                except MarketError as exc:
                    if exc.code == "unsupported":
                        last_unsupported = exc
                        continue
                    raise
        if not started:
            raise last_unsupported or MarketError(
                "unsupported", t("None of the selected instruments support the requested recording kind")
            )
        return {"started": started, "recordings": self.market.microstructure.list_recordings()}

    async def _stop_recording(self, value: dict, _ctx) -> dict:
        rec_id = value.get("id")
        if not rec_id:
            raise MarketError("invalid_input", t("Give a recording id"))
        await self.market.microstructure.stop_recording(str(rec_id))
        return {"stopped": True, "recordings": self.market.microstructure.list_recordings()}

    async def _delete_source_data(self, value: dict, _ctx) -> dict:
        source_id = str(value.get("source") or "").strip()
        if not source_id:
            raise MarketError("invalid_input", t("Give a source id"))

        def purge() -> int:
            deleted = 0
            for key in list(self.market.store.keys(environment=None)):
                pointer = self.market.store.pointer(key)
                if pointer and pointer.get("source") == source_id:
                    self.market.store.delete(key)
                    deleted += 1
            return deleted

        return {"deleted": await in_worker(purge)}

    async def _get_lists(self, _value: dict, workspace_id) -> dict:
        """Dynamic lists for the Get data panel: watchlists, saved screens, historical indices (from members coverage),
        equity & enabled crypto markets split by spot/perpetual (count > 0 only), plus real per-market capabilities
        (downloadKinds & recordKinds) computed from enabled sources and period depths."""
        from .display import place_name
        from .sources.crypto import VENUES

        # Dynamically discover historical indices from read_coverage(data="members") / research.describe(kinds=["members"]).
        members_info = await self.market.research.describe({"kinds": ["members"]})

        def build() -> dict:
            now = now_ns()
            watchlists = []
            if workspace_id:
                for wl in self.market.watchlists.all(workspace_id):
                    members = [m["instrument"] for s in wl["sections"] for m in s["members"]]
                    if not members:
                        continue
                    venues = {m.get("venueId") for m in members if m.get("venueId")}
                    wl_venue: str | None = None
                    wl_mt: str | None = None
                    if venues == {"CN"}:
                        mkt = "cn"
                    elif venues == {"US"}:
                        mkt = "us"
                    elif venues == {"HK"}:
                        mkt = "hk"
                    elif venues == {"FX"}:
                        mkt = "fx"
                    elif venues and all(v not in {"CN", "US", "HK", "FX"} and not str(v).startswith("mt5:") for v in venues):
                        mkt = "crypto"
                        if len(venues) == 1:
                            wl_venue = next(iter(venues))
                            mts = {
                                "swap" if (m.get("marketType") or "").lower() in ("swap", "perpetual")
                                else (m.get("marketType") or "").lower()
                                for m in members
                            }
                            if len(mts) == 1 and next(iter(mts)) in ("spot", "swap"):
                                wl_mt = next(iter(mts))
                    else:
                        mkt = "mixed"
                    item: dict[str, Any] = {
                        "id": wl["id"], "name": wl["name"], "count": len(members),
                        "market": mkt, "symbols": [m["instrumentId"] for m in members],
                        "items": [
                            {
                                "instrumentId": m["instrumentId"],
                                "symbol": self.market.public.spelling(m),
                                "venue": m.get("venueId") or "",
                                "marketType": m.get("marketType"),
                            }
                            for m in members
                        ],
                    }
                    if wl_venue:
                        item["venue"] = wl_venue
                    if wl_mt:
                        item["marketType"] = wl_mt
                    watchlists.append(item)

            screens = []
            if workspace_id:
                for sc in self.market.screens.all(workspace_id):
                    scope = sc.get("scope") or {}
                    single_mkt = scope.get("market")
                    single_ven = scope.get("venue")
                    scope_markets = scope.get("markets") or ([single_mkt] if single_mkt else [])
                    scope_venues = scope.get("venues") or ([single_ven] if single_ven else [])
                    sc_symbols: list[str] = list(scope.get("symbols") or [])
                    if scope.get("watchlistId"):
                        try:
                            wl = self.market.watchlists.get(workspace_id, scope["watchlistId"])
                            sc_symbols = [m["instrument"]["instrumentId"] for s in wl["sections"] for m in s["members"]]
                        except MarketError:
                            sc_symbols = []
                    if scope_markets == ["CN"]:
                        mkt, target_mkt = "cn", "CN"
                    elif scope_markets == ["US"]:
                        mkt, target_mkt = "us", "US"
                    elif scope_markets == ["HK"]:
                        mkt, target_mkt = "hk", "HK"
                    elif scope_markets == ["FX"]:
                        mkt, target_mkt = "fx", "FX"
                    elif scope_venues:
                        mkt, target_mkt = "crypto", scope_venues[0] if len(scope_venues) == 1 else "crypto"
                    elif str(single_mkt or "").lower() == "crypto":
                        mkt, target_mkt = "crypto", "crypto"
                    else:
                        mkt, target_mkt = "mixed", scope_markets[0] if len(scope_markets) == 1 else None
                    screens.append({
                        "id": sc["id"], "name": sc["name"], "market": mkt,
                        "targetMarket": target_mkt,
                        "symbols": sc_symbols or None,
                        "scope": scope,
                    })

            # Dynamic historical indices from members coverage (filter out count == 0; bilingual clean names).
            indices = []
            for idx_item in (members_info or {}).get("indices") or []:
                rec = idx_item.get("index") or {}
                sym = self.market.public.spelling(rec) if rec else ""
                if not sym:
                    continue
                doc = self.market.research.documents["members"].read(rec["instrumentId"])
                active_cnt = len(_active_member_rows(doc))
                if active_cnt <= 0:
                    continue
                v = str(rec.get("venueId") or "US")
                mkt = "cn" if v == "CN" else "hk" if v == "HK" else "us"
                indices.append({
                    "id": rec["instrumentId"],
                    "name": _index_display_name(sym, rec.get("name")),
                    "symbol": sym,
                    "count": active_cnt,
                    "market": mkt,
                    "source": idx_item.get("source"),
                })

            # Live catalog counts per whole market & per enabled crypto exchange (strict spot vs perpetual).
            counts: dict[str, int] = {"CN": 0, "US": 0, "HK": 0, "FX": 0}
            crypto_counts: dict[tuple[str, str], int] = {}
            db = self.market.identity.db()
            for market_key, raw_rec in db.execute(
                "select market, record from instruments where merged_into is null and active=1"
            ):
                if market_key in counts:
                    counts[market_key] += 1
                elif market_key in VENUES:
                    try:
                        mt = str(json.loads(raw_rec).get("marketType") or "").lower()
                    except ValueError:
                        mt = ""
                    if mt in ("swap", "perpetual"):
                        bucket = "swap"
                    elif mt == "spot":
                        bucket = "spot"
                    else:
                        # Options, dated futures, etc. must NEVER be miscounted into Spot!
                        continue
                    crypto_counts[(market_key, bucket)] = crypto_counts.get((market_key, bucket), 0) + 1

            equity_markets: list[dict[str, Any]] = [
                item for item in (
                    {"id": "CN", "name": t("A-shares"), "market": "cn", "count": counts["CN"], "supportsDelisted": True},
                    {"id": "US", "name": t("US"), "market": "us", "count": counts["US"], "supportsDelisted": True},
                    {"id": "HK", "name": t("HK"), "market": "hk", "count": counts["HK"], "supportsDelisted": False},
                    {"id": "FX", "name": t("FX and metals"), "market": "fx", "count": counts["FX"], "supportsDelisted": False},
                )
                if item["count"] > 0
            ]

            crypto_markets: list[dict[str, Any]] = []
            for venue_id in sorted(VENUES):
                entry = self.market.registry.entries.get(venue_id)
                if entry is None or not self.market.registry.enabled(venue_id):
                    continue
                vname = place_name(venue_id)
                spot_cnt = crypto_counts.get((venue_id, "spot"), 0)
                if spot_cnt > 0:
                    crypto_markets.append({
                        "id": f"crypto:{venue_id}:spot",
                        "listKey": f"crypto:{venue_id}:spot",
                        "name": t("{venue} · Spot", venue=vname),
                        "market": "crypto",
                        "venue": venue_id,
                        "marketType": "spot",
                        "count": spot_cnt,
                        "supportsDelisted": False,
                    })
                swap_cnt = crypto_counts.get((venue_id, "swap"), 0)
                if swap_cnt > 0:
                    crypto_markets.append({
                        "id": f"crypto:{venue_id}:swap",
                        "listKey": f"crypto:{venue_id}:swap",
                        "name": t("{venue} · Perpetual", venue=vname),
                        "market": "crypto",
                        "venue": venue_id,
                        "marketType": "swap",
                        "count": swap_cnt,
                        "supportsDelisted": False,
                    })

            markets: list[dict[str, Any]] = [*equity_markets, *crypto_markets]

            # Build real per-market capabilities from enabled sources & declared periods.
            capabilities = self._build_capabilities(now)

            # Backward-compatible sourceMap derived from real capabilities.
            def _cap_source(cap_key: str, item_id: str, *, record: bool = False) -> str | None:
                bucket = capabilities.get(cap_key) or {}
                rows = bucket.get("recordKinds" if record else "downloadKinds") or []
                found = next((r for r in rows if r["id"] == item_id), None)
                return found["sourceName"] if found else None

            source_map: dict[str, dict[str, str | None]] = {}
            for m_key in ("cn", "us", "hk", "fx", "crypto"):
                source_map[m_key] = {
                    "daily": _cap_source(m_key, "bars:1d"),
                    "1m": _cap_source(m_key, "bars:1m"),
                    "5m": _cap_source(m_key, "bars:5m"),
                    "1h": _cap_source(m_key, "bars:1h"),
                    "trades": _cap_source(m_key, "trades"),
                    "order_book": _cap_source(m_key, "order_book"),
                    "quotes": _cap_source(m_key, "quotes"),
                    "actions": _cap_source(m_key, "actions"),
                    "financials": _cap_source(m_key, "financials"),
                    "funding": _cap_source(m_key, "funding_rate"),
                    "oi": _cap_source(m_key, "open_interest"),
                    "lhb": _cap_source(m_key, "dragon_tiger"),
                    "margin": _cap_source(m_key, "margin"),
                    "rec_trades": _cap_source(m_key, "trades", record=True),
                    "rec_book": _cap_source(m_key, "order_book", record=True),
                }
            for venue_id in sorted(VENUES):
                if not self.market.registry.enabled(venue_id):
                    continue
                ck = f"crypto:{venue_id}"
                source_map[ck] = {
                    "daily": _cap_source(ck, "bars:1d"),
                    "1m": _cap_source(ck, "bars:1m"),
                    "5m": _cap_source(ck, "bars:5m"),
                    "1h": _cap_source(ck, "bars:1h"),
                    "trades": _cap_source(ck, "trades"),
                    "order_book": _cap_source(ck, "order_book"),
                    "funding": _cap_source(ck, "funding_rate"),
                    "oi": _cap_source(ck, "open_interest"),
                    "rec_trades": _cap_source(ck, "trades", record=True),
                    "rec_book": _cap_source(ck, "order_book", record=True),
                }

            return {
                "watchlists": watchlists,
                "screens": screens,
                "indices": indices,
                "equityMarkets": equity_markets,
                "cryptoMarkets": crypto_markets,
                "markets": markets,
                "capabilities": capabilities,
                "sourceMap": source_map,
            }

        return await in_worker(build)

    def _source_label(self, source_id: str) -> str:
        ref = self.market.source_ref(source_id)
        name = ref["name"] if ref else source_id
        return t(name)

    def _probe_bars_capability(self, probe: dict, tf: str, cal_id: str, now: int) -> tuple[str, dict | None] | None:
        """Mirror ``data.plan`` so we only advertise bar timeframes an enabled source can actually serve."""
        intraday = bars.is_intraday(tf)
        if not intraday:
            ranked = self.market.registry.rank(probe, "bars", "1d", history=True)
            if ranked:
                sid = ranked[0][0]
                period = next(
                    (p for p in self.market.registry.periods(sid, probe, "bars") if p["timeframe"] == "1d"),
                    None,
                )
                if period is not None:
                    return sid, period
            if calendars.canonical(cal_id) != calendars.CONTINUOUS:
                return None
        ranked = self.market.registry.rank(probe, "bars", tf if intraday else "1m", history=True)
        if not ranked:
            return None
        sid = ranked[0][0]
        dividing = [
            p for p in self.market.registry.periods(sid, probe, "bars")
            if bars.is_intraday(p["timeframe"]) and bars.divides(p["timeframe"], tf, cal_id)
        ]
        if not dividing:
            return None
        best = min(dividing, key=lambda p: period_start(p, "last", now))
        return sid, best

    def _capabilities_for_probes(
        self,
        probes: list[tuple[dict, str]],
        now: int,
        *,
        allow_order_book_record: bool,
    ) -> dict[str, list[dict[str, Any]]]:
        """Compute real historical ``downloadKinds`` and live ``recordKinds`` for one market/venue probe set."""
        registry = self.market.registry
        download_kinds: list[dict[str, Any]] = []
        record_kinds: list[dict[str, Any]] = []
        primary_probe = probes[0][0]
        is_crypto = primary_probe["identityVersion"] == 1
        venue_id = primary_probe["venueId"]

        # 1. Bar timeframes (Daily, 1 hour, 5 minutes, 1 minute)
        for tf, label in (
            ("1d", t("Daily")),
            ("1h", t("1 hour")),
            ("5m", t("5 minutes")),
            ("1m", t("1 minute")),
        ):
            matched: tuple[str, dict | None] | None = None
            for probe, cal_id in probes:
                matched = self._probe_bars_capability(probe, tf, cal_id, now)
                if matched is not None:
                    break
            if matched is None:
                continue
            sid, period = matched
            entry = registry.entries.get(sid)
            depth_label, max_days = _depth_info(period, now)
            download_kinds.append({
                "id": f"bars:{tf}",
                "fetchKind": {"kind": "bars", "timeframe": tf},
                "label": label,
                "sourceId": sid,
                "sourceName": self._source_label(sid),
                "depthLabel": depth_label or "",
                "maxDays": max_days,
                "paid": bool(entry and entry.descriptor.get("paid")),
            })

        # 2. Extra historical kinds (series capabilities & research kinds)
        extra_specs: list[tuple[str, str, bool, bool]] = []
        if not is_crypto:
            if venue_id in ("CN", "US", "HK"):
                extra_specs.append(("actions", t("Corporate actions"), False, False))
                extra_specs.append(("financials", t("Financials"), False, False))
            if venue_id == "CN":
                extra_specs.append(("dragon_tiger", t("Dragon-Tiger list"), False, False))
                extra_specs.append(("margin", t("Margin trading"), False, False))
            extra_specs.append(("trades", t("Trades"), True, True))
            extra_specs.append(("quotes", t("Quotes"), True, True))
            extra_specs.append(("order_book", t("Order-book snapshots"), True, True))
        else:
            extra_specs.extend([
                ("funding_rate", t("Funding"), True, True),
                ("open_interest", t("Open interest"), True, True),
                ("trades", t("Trades"), True, True),
                ("order_book", t("Order-book snapshots"), True, True),
            ])

        for kind_name, label, require_periods, history_only in extra_specs:
            chosen: tuple[str, dict] | None = None
            for probe, _cal_id in probes:
                ranked = registry.rank(probe, kind_name, "1m" if kind_name == "order_book" else None,
                                       history=history_only)
                for sid, cov_row in ranked:
                    # CN Tencent intraday trades are live/same-day only — NEVER offer in historical downloads!
                    if kind_name == "trades" and sid == "tencent":
                        continue
                    periods = cov_row.get("periods") or []
                    if require_periods and not periods:
                        continue
                    if kind_name == "trades" and periods:
                        first_depth = str(periods[0].get("depth") or "")
                        if first_depth == "P1D" and not periods[0].get("archives"):
                            continue
                    chosen = (sid, cov_row)
                    break
                if chosen is not None:
                    break
            if chosen is None:
                continue
            sid, cov_row = chosen
            entry = registry.entries.get(sid)
            periods = cov_row.get("periods") or []
            best_period = min(periods, key=lambda p: period_start(p, "last", now)) if periods else None
            if sid == "tardis" and entry is not None and not getattr(entry.source, "key_configured", False):
                depth_label, max_days = t("1st of month"), None
            else:
                depth_label, max_days = _depth_info(best_period, now)
            download_kinds.append({
                "id": kind_name,
                "fetchKind": {"kind": kind_name},
                "label": label,
                "sourceId": sid,
                "sourceName": self._source_label(sid),
                "depthLabel": depth_label or "",
                "maxDays": max_days,
                "paid": bool(entry and entry.descriptor.get("paid")),
            })

        # 3. Live recording kinds (Trades, and Order-book snapshots where supported — NEVER for CN!)
        for rec_kind, label in (("trades", t("Trades")), ("order_book", t("Order-book snapshots"))):
            if rec_kind == "order_book" and not allow_order_book_record:
                continue
            rec_sid: str | None = None
            for probe, _cal_id in probes:
                ranked = registry.rank(probe, rec_kind, None, history=False)
                for sid, cov_row in ranked:
                    if cov_row.get("live") in ("realtime", "delayed"):
                        rec_sid = sid
                        break
                if rec_sid is not None:
                    break
            if rec_sid is None:
                continue
            src_name = self._source_label(rec_sid)
            note = f"{t('once a minute')} · {src_name}" if rec_kind == "order_book" else src_name
            record_kinds.append({
                "id": rec_kind,
                "label": label,
                "sourceId": rec_sid,
                "sourceName": src_name,
                "note": note,
            })

        return {"downloadKinds": download_kinds, "recordKinds": record_kinds}

    def _build_capabilities(self, now: int) -> dict[str, dict[str, list[dict[str, Any]]]]:
        from .sources.crypto import VENUES

        caps: dict[str, dict[str, list[dict[str, Any]]]] = {
            "cn": self._capabilities_for_probes(
                [({"identityVersion": 2, "venueId": "CN", "assetClass": "equity", "marketType": "spot"}, "XSHG")],
                now, allow_order_book_record=False,
            ),
            "us": self._capabilities_for_probes(
                [({"identityVersion": 2, "venueId": "US", "assetClass": "equity", "marketType": "spot"}, "XNYS")],
                now, allow_order_book_record=False,
            ),
            "hk": self._capabilities_for_probes(
                [({"identityVersion": 2, "venueId": "HK", "assetClass": "equity", "marketType": "spot"}, "XHKG")],
                now, allow_order_book_record=False,
            ),
            "fx": self._capabilities_for_probes(
                [
                    ({"identityVersion": 2, "venueId": "FX", "assetClass": "precious_metal", "marketType": "spot"}, calendars.FX_24_5),
                    ({"identityVersion": 2, "venueId": "FX", "assetClass": "fx", "marketType": "spot"}, "24_7"),
                ],
                now, allow_order_book_record=False,
            ),
        }

        enabled_venues = [v for v in sorted(VENUES) if self.market.registry.enabled(v)]
        for venue_id in enabled_venues:
            spot_probe = {"identityVersion": 1, "venueId": venue_id, "assetClass": "crypto", "marketType": "spot"}
            swap_probe = {"identityVersion": 1, "venueId": venue_id, "assetClass": "crypto", "marketType": "swap"}
            caps[f"crypto:{venue_id}:spot"] = self._capabilities_for_probes(
                [(spot_probe, "24_7")], now, allow_order_book_record=True,
            )
            swap_caps = self._capabilities_for_probes(
                [(swap_probe, "24_7")], now, allow_order_book_record=True,
            )
            caps[f"crypto:{venue_id}:swap"] = swap_caps
            caps[f"crypto:{venue_id}"] = swap_caps

        # Aggregate "crypto" capabilities from the best enabled exchange (prefer binance/okx when enabled).
        default_crypto = next((v for v in ("binance", "okx", "bybit") if v in enabled_venues),
                              enabled_venues[0] if enabled_venues else None)
        if default_crypto is not None:
            caps["crypto"] = caps[f"crypto:{default_crypto}:swap"]
        else:
            caps["crypto"] = {"downloadKinds": [], "recordKinds": []}

        # Mixed-market lists: deduplicated union across active markets.
        merged_dl: dict[str, dict[str, Any]] = {}
        merged_rec: dict[str, dict[str, Any]] = {}
        for m_key in ("cn", "us", "hk", "fx", "crypto"):
            for item in caps[m_key]["downloadKinds"]:
                merged_dl.setdefault(item["id"], item)
            for item in caps[m_key]["recordKinds"]:
                merged_rec.setdefault(item["id"], item)
        caps["mixed"] = {
            "downloadKinds": list(merged_dl.values()),
            "recordKinds": list(merged_rec.values()),
        }
        return caps

    async def _configure_network(self, value: dict, _ctx) -> dict:
        """Per-source network routing override (global / direct / custom proxy with optional secret password)."""
        source_id = str(value.get("source") or "").strip()
        if not source_id:
            raise MarketError("invalid_input", t("Give a source id"))
        updated = await self.market.configure_source_network(source_id, value)
        return {"changed": True, "network": updated}

    async def _configure(self, value: dict, _ctx) -> dict:
        """Settings typed in the panel, keys included (the user's own hand; AI cannot set keys)."""
        source_id = value["source"]
        settings = value["settings"]
        entry = self.market.registry.entry(source_id)
        declared = {item["name"]: item for item in entry.descriptor.get("settings") or []}
        sets_secret = any(
            declared.get(name, {}).get("secret") and item is not None and (not isinstance(item, str) or item.strip())
            for name, item in settings.items()
        )
        verify_paid = sets_secret and entry.descriptor["credentials"] == "required" and self.market.registry.enabled(source_id)
        await self.market.admin.configure(source_id, settings, allow_secrets=True, defer_switch=verify_paid)
        if verify_paid and entry.source.key_configured:
            test_result = await self.market.admin.test(source_id)
            if test_result["unreachable"] is None and not test_result["failed"]:
                if entry.source.supports("catalog"):
                    self.market.instruments.start_loading()
                if hasattr(entry.source, "code_history"):
                    self.market.track_task(asyncio.ensure_future(self.market.load_code_history(force=True)))
                self.market.admin.start_switch()
            return {"changed": True, "test": test_result}
        return {"changed": True}

    # ── jobs, disk, folders ─────────────────────────────────────────────────

    async def _jobs(self, _value: dict, workspace_id) -> dict:
        # The panel polls this every few seconds: a job's request names its first target and counts the rest
        # (an "update all" job listed a thousand instruments, 1.1 MB on every poll).
        return {"jobs": [self.market.jobs.summary(record) for record in self.market.jobs.list(workspace_id)[:50]]}

    async def _cancel(self, value: dict, workspace_id) -> dict:
        return await self.market.jobs.control("cancel", value["jobId"], workspace_id)

    async def _resume(self, value: dict, workspace_id) -> dict:
        return await self.market.jobs.control("resume", value["jobId"], workspace_id)

    async def _disk(self, value: dict, ctx) -> dict:
        folder = await self.market.folder(value.get("folder"), ctx) if value.get("folder") else self.market.root
        target = folder
        while not target.exists() and target.parent != target:
            target = target.parent
        usage = await in_worker(shutil.disk_usage, target)
        return {"drive": target.anchor or str(target), "free": usage.free, "folder": str(folder)}

    async def _folder(self, value: dict, ctx) -> dict:
        return {"folder": str(await self.market.folder(value.get("folder"), ctx))}

    async def _scan(self, value: dict, workspace_id) -> dict:
        folder = await self.market.folder(value.get("folder"), workspace_id)
        return await self.market.write_data.scan_folder(folder, value.get("spec") or {})

    async def _rebuild_merged(self, _value: dict, _ctx) -> dict:
        """Rebuild yearly merged daily Parquet files, factors.parquet, and financials.parquet from local series."""
        return await in_worker(self.market.merged.rebuild)

    async def _import(self, value: dict, workspace_id) -> dict:
        folder = await self.market.folder(value.get("folder"), workspace_id)
        return await self.market.write_data.import_folder(folder, value.get("spec") or {})

    # ── board views (Markets, Screener presets, Events, Detail) ──────────────

    async def _board_overview(self, value: dict, workspace_id) -> dict:
        return await self.market.board.overview(value, workspace_id)

    async def _board_sectors(self, value: dict, _ctx) -> dict:
        return await self.market.board.sectors(value)

    async def _board_lhb(self, value: dict, _ctx) -> dict:
        return await self.market.board.lhb(value)

    async def _board_global(self, value: dict, workspace_id) -> dict:
        return await self.market.board.global_view(workspace_id, value)

    async def _board_detail(self, value: dict, _ctx) -> dict:
        return await self.market.board.instrument_detail(value)

    async def _board_events(self, value: dict, workspace_id) -> dict:
        return await self.market.board.events_view(value, workspace_id)

    async def _board_presets(self, _value: dict, _ctx) -> dict:
        return {"presets": self.market.screener.presets()}

    async def _board_set_benchmarks(self, value: dict, workspace_id) -> dict:
        market_name = str(value.get("market") or "a-shares")
        items = list(value.get("items") or [])
        saved = await in_worker(self.market.board.set_benchmarks, market_name, items, workspace_id)
        return {"benchmarks": saved}

    async def _board_set_global(self, value: dict, workspace_id) -> dict:
        groups = list(value.get("groups") or [])
        saved = await in_worker(self.market.board.set_global_groups, groups, workspace_id)
        return {"groups": saved}

    async def _board_set_provider(self, value: dict, _ctx) -> dict:
        provider = str(value.get("provider") or "").strip()
        enabled = bool(value.get("enabled", True))
        if not provider:
            raise MarketError("invalid_input", t("Give a provider id"))
        await in_worker(self.market.intel.store.set_provider_enabled, provider, enabled)
        return {"provider": provider, "enabled": enabled}

    async def _board_list_rows(self, value: dict, workspace_id) -> dict:
        return await self.market.board.list_rows(value, workspace_id)

    async def _board_watchlist_metrics(self, value: dict, workspace_id) -> dict:
        return await self.market.board.watchlist_metrics(value, workspace_id)


def _dedup_display_coverage(rows: list[dict]) -> list[dict]:
    """Deduplicate coverage rows that render identically in the Sources 'Gives' table (e.g. spot & swap trades)."""
    seen: set[tuple] = set()
    out: list[dict] = []
    for row in rows:
        scope = row.get("scope") or {}
        periods = row.get("periods") or []
        key = (
            tuple(scope.get("markets") or ()),
            tuple(scope.get("venues") or ()),
            row.get("kind"),
            tuple(p.get("timeframe") for p in periods),
            periods[0].get("depth") if periods else None,
            row.get("historyRole"),
            row.get("live"),
            tuple(row.get("priceBases") or ()),
        )
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
    return out


def _series_of(record: dict, row: dict) -> dict:
    """The series a library row stores, as callers name it (export, chart)."""
    model = MarketInstrument.from_wire(record)
    if row["kind"].startswith("import:"):
        return MarketSeries(instrumentId=record["instrumentId"], capability="ohlcv", timeframe=row["timeframe"],
                            sessionScope="continuous" if record["identityVersion"] == 1 else "regular",
                            adjustment="raw" if record.get("adjustmentEligible") else "not_applicable",
                            importId=row["kind"][len("import:"):]).to_dict()
    if row["kind"] == "ohlcv":
        return ohlcv_series(model, row["timeframe"] or "1d", price_basis=row["priceBasis"]).to_dict()
    if row["kind"] == "derived_value":
        return derived_value_series(model, row["provider"], row["key"], timeframe=row.get("timeframe")).to_dict()
    return market_data_series(model, row["kind"], timeframe=row["timeframe"]).to_dict()


_INDEX_LABELS: dict[str, str] = {
    "^GSPC": "S&P 500",
    "000300.SH": "CSI 300",
    "000905.SH": "CSI 500",
    "000016.SH": "SSE 50",
    "^HSI": "Hang Seng",
    "^NDX": "Nasdaq 100",
    "^DJI": "Dow Jones",
    "^RUT": "Russell 2000",
}


def _index_display_name(symbol: str, raw_name: str | None) -> str:
    code = symbol.split(":", 1)[-1].upper()
    if code in _INDEX_LABELS:
        return t(_INDEX_LABELS[code])
    return raw_name or symbol


def _active_member_rows(doc: dict | None) -> list[dict]:
    """Return deduplicated currently-active member rows from a research/members document."""
    rows = (doc or {}).get("rows") or []
    if not rows:
        return []
    open_ended = [r for r in rows if r.get("until") is None and r.get("end") is None]
    if open_ended:
        seen: set[str] = set()
        out: list[dict] = []
        for r in open_ended:
            key = str(r.get("instrumentId") or r.get("code") or "")
            if key and key not in seen:
                seen.add(key)
                out.append(r)
        return out
    latest_until = max((int(r["until"]) for r in rows if r.get("until") is not None), default=0)
    if latest_until > 0:
        seen = set()
        out = []
        for r in rows:
            if r.get("until") is not None and int(r["until"]) >= latest_until:
                key = str(r.get("instrumentId") or r.get("code") or "")
                if key and key not in seen:
                    seen.add(key)
                    out.append(r)
        return out
    return []


def _depth_info(period: dict | None, now: int) -> tuple[str | None, int | None]:
    """Human-readable history depth label and optional rolling maxDays from a coverage period."""
    if not period:
        return None, None
    start_ns = period_start(period, "last", now)
    span_ns = max(0, now - start_ns)
    days = max(1, int(span_ns // DAY_NS))
    depth_raw = str(period.get("depth") or "")
    if depth_raw.startswith("P") and not period.get("archives"):
        if span_ns < 2 * DAY_NS:
            hours = max(1, round(span_ns / (3600 * 10**9)))
            return t("{count} hours", count=hours), days
        if days <= 400:
            return t("{count} days", count=days), days
        years = max(1, round(days / 365))
        return (t("1 year") if years == 1 else t("{count} years", count=years)), days
    year = int(iso_of_ns(start_ns)[:4])
    return t("since {year}", year=year), None
