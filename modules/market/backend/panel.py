"""The Market panel's private route (``market.panel``): what the panel shows and the user-only steps.

The library rows come from the same code as ``read_data(view=local)``, so both give the
same numbers. Folders the user names here may be anywhere on disk; a relative folder is
inside the workspace's folder.
"""

from __future__ import annotations

import asyncio
import shutil

import numpy as np
from talyx_sdk.i18n import t

from vocabulary.instruments import MarketInstrument, MarketSeries, market_data_series, ohlcv_series

from . import bars, calendars, library
from .common import MarketError, iso_of_ns, now_ns
from .library import time_text
from .routing import in_worker
from .store import SeriesKey, Spans

LIBRARY_COLUMNS = ("instrumentId", "symbol", "venue", "kind", "timeframe", "priceBasis", "rows", "first", "last", "gaps", "bytes",
                   "source", "status", "name", "delistedAt", "importId", "former")
LIBRARY_PAGE = 2_000  # series a page: about 0.9 MB of rows, within the bridge's 2 MB frame
DENSITY_BINS = 120


def dataset_of(row: dict) -> str:
    """The dataset a library row belongs to: one market or venue × stored kind × period, or one import."""
    if row["kind"].startswith("import:"):
        return row["kind"]
    return f"{row['venue']}|{row['kind']}|{row['timeframe'] or ''}"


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

    async def call(self, value: dict, workspace_id=None) -> dict:
        op = value["op"]
        handler = getattr(self, "_" + op, None)
        if handler is None:
            raise MarketError("invalid_input", t("Unknown panel operation {op}", op=op))
        return await handler(value, workspace_id)

    # ── library ─────────────────────────────────────────────────────────────

    async def _library(self, value: dict, _ctx) -> dict:
        # Thousands of rows each read their identity record and codes: off the event loop (the panel asks every
        # 2 s while a fetch runs, and on the loop that stalled live charts by up to half a second).
        if value.get("dataset") or value.get("query"):
            return await in_worker(self.library_rows, value.get("dataset"), value.get("query") or "",
                                   int(value.get("offset") or 0))
        return await in_worker(self.library_view)

    def library_view(self) -> dict:
        """One row a dataset (``dataset_of``): what All data shows, the counts its drill-down and the Sources page
        read, and how many of its instruments have rows across the overview's time axis (``DENSITY_BINS`` slices
        from 1 January of the earliest year to today). A dataset's series come from ``library_rows``: the answer
        goes over the bridge (2 MB a frame) every 10 s while a fetch runs, and all series at once reached that
        frame at about ten thousand."""
        series = library.series_rows(self.market, {})
        groups: dict[str, list[dict]] = {}
        for row in series:
            groups.setdefault(dataset_of(row), []).append(row)
        days = {id(row): (_day(row["first"]), _day(row["last"])) for row in series}
        start = np.datetime64(f"{min((first for first, _last in days.values()), default=_today())[:4]}-01-01")
        axis = (start, np.datetime64(_today()))
        datasets = []
        for dataset_id, rows in groups.items():
            first, last = min(rows, key=lambda r: r["_first"]), max(rows, key=lambda r: r["_last"])
            statuses, held = {}, {}
            for row in rows:
                statuses[row["status"]] = statuses.get(row["status"], 0) + 1
                if row["source"]:
                    count, size = held.get(row["source"], (0, 0))
                    held[row["source"]] = (count + 1, size + row["bytes"])
            datasets.append({
                "id": dataset_id, "dataset": first["venue"], "kind": first["kind"], "timeframe": first["timeframe"],
                "importId": first["kind"][len("import:"):] if first["kind"].startswith("import:") else None,
                "instruments": len(rows), "rows": sum(row["rows"] for row in rows),
                "bytes": sum(row["bytes"] for row in rows), "fillableGaps": sum(row["gaps"] for row in rows),
                "first": first["first"], "last": last["last"],
                "sources": list(dict.fromkeys(row["source"] for row in rows if row["source"])),
                "statuses": statuses, "held": [[source, count, size] for source, (count, size) in held.items()],
                "density": density([days[id(row)] for row in rows], axis)})
        imports = [self.market.write_data.imports.read(i) for i in self.market.write_data.imports.ids()]
        return {"datasets": datasets, "imports": [i for i in imports if i], "now": str(now_ns())}

    def library_rows(self, dataset: str | None, query: str, offset: int) -> dict:
        """One dataset's series (or, without one, those whose code, former code or name holds every word of
        ``query``) as rows of LIBRARY_COLUMNS, ``LIBRARY_PAGE`` at a time from ``offset``; ``next`` is where the
        next page starts. Records and series ids for fetch and export come from ``selections``."""
        identity = self.market.identity
        words = query.upper().split()
        rows = []
        for row in library.series_rows(self.market, {}):
            if dataset and dataset_of(row) != dataset:
                continue
            record = row["_record"]
            former = [item for item in identity.codes(row["instrumentId"]) if item["code"] != row["symbol"]] \
                if record.get("identityVersion") == 2 else []
            text = " ".join([row["symbol"], record.get("name") or "", *(item["code"] for item in former)]).upper()
            if not all(word in text for word in words):
                continue
            values = {**row, "name": record.get("name"), "delistedAt": record.get("delistedAt"),
                      "importId": row["kind"][len("import:"):] if row["kind"].startswith("import:") else None,
                      "former": [{"code": item["code"], "until": item.get("until")} for item in former] or None}
            rows.append([values[name] for name in LIBRARY_COLUMNS])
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
            for row in library.series_rows(self.market, {}):
                if row["kind"].startswith("import:") or (wanted and dataset_of(row) not in wanted):
                    continue
                price_basis = row.get("priceBasis") or "last"
                group = groups.setdefault((row["kind"], row["timeframe"], price_basis), {"ids": [], "start": row["last"]})
                group["ids"].append(row["instrumentId"])
                group["start"] = min(group["start"], row["last"])
            # fetch takes at most 10,000 symbols a call
            out = []
            for (kind, timeframe, price_basis), group in groups.items():
                if kind == "ohlcv":
                    item_kind: dict = {"kind": "bars", "timeframe": timeframe or "1d"}
                    if price_basis != "last":
                        item_kind["priceBasis"] = price_basis
                else:
                    item_kind = {"kind": kind}
                ids = list(dict.fromkeys(group["ids"]))
                for at in range(0, len(ids), 10_000):
                    out.append({"symbols": ids[at:at + 10_000], "data": [item_kind], "start": group["start"][:10]})
            return out
        return {"requests": await in_worker(build)}

    async def _selections(self, value: dict, _ctx) -> dict:
        """The instrument records and series ids of library rows the user chose, as fetch and export take them."""
        def build():
            out = []
            for item in value["series"]:
                record = self.market.instrument_record({"instrumentId": item["instrumentId"]})
                kind = f"import:{item['importId']}" if item.get("importId") else item["kind"]
                out.append({"instrument": record, "series": _series_of(record, {"kind": kind, "timeframe": item["timeframe"],
                                                                                "priceBasis": item["priceBasis"]})})
            return out
        return {"selections": await in_worker(build)}

    async def _detail(self, value: dict, _ctx) -> dict:
        """One stored series: its record, stored spans and gaps, codes over time, actions and latest rows."""
        record = self.market.instrument_record({"instrumentId": value["instrumentId"]}) \
            if "instrumentId" in value else None
        if record is None:
            raise MarketError("not_found", t("No such instrument"))
        key = SeriesKey(record["instrumentId"], value.get("capability", "ohlcv"), value.get("priceBasis", "last"),
                        value.get("sessionScope", "continuous" if record["identityVersion"] == 1 else "regular"),
                        value.get("timeframe"), value.get("importId"))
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
            page = await self.market.data.page(record, series, end=end_before, limit=limit, fill="none")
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
        codes = self.market.identity.codes(record["instrumentId"]) if record["identityVersion"] == 2 else []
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
        """read_source's list with what the panel needs to draw each row (key kind, local program, coverage)."""
        admin, out = self.market.admin, []
        for source_id in sorted(self.market.registry.entries):
            entry = self.market.registry.entry(source_id)
            details = admin.details(source_id)
            out.append({**admin.row(source_id), "credentials": entry.descriptor["credentials"],
                        "localGateway": bool(entry.descriptor.get("localGateway")),
                        "coverage": details["coverage"]["rows"], "settings": details["settings"],
                        "lastTest": details["lastTest"]})
        return {"sources": out, "selection": admin.selection()}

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

    async def _import(self, value: dict, workspace_id) -> dict:
        folder = await self.market.folder(value.get("folder"), workspace_id)
        return await self.market.write_data.import_folder(folder, value.get("spec") or {})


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
    return market_data_series(model, row["kind"], timeframe=row["timeframe"]).to_dict()
