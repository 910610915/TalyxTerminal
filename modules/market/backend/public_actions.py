"""Public Market requests adapted to the same services used by the panel."""

from __future__ import annotations

from datetime import date
from functools import lru_cache

import orjson
from talyx_sdk.i18n import t

from . import calendars, capabilities, derived, library
from .common import MarketError
from .public_data import PublicData, columns, iso, local_day, make_series
from .public_identity import fits, instant, offset
from .research import KINDS
from .routing import in_worker

# Terms travel as a single RPC result (16 MiB frame including envelope).
TERMS_PAGE_BYTES = 8 * 1024 * 1024


@lru_cache(maxsize=16_384)
def _session_instant(value):
    # One exchange's sessions are shared by all its instruments.
    return iso(value)


def _public_terms(item):
    """Translate the timestamp fields without recursively visiting every OHLC and price map."""
    stock = item.get("stock")
    if stock:
        stock = dict(stock)
        sessions = stock.pop("sessions")
        stock = clocks(stock, {"acquiredAt", "effectiveTime", "publishedAt"})
        stock["sessions"] = [
            {**row, "openAt": _session_instant(row["openAt"]), "closeAt": _session_instant(row["closeAt"])}
            for row in sessions
        ]
        item = {**item, "stock": stock}
    return item, len(orjson.dumps(item)) + 1


def clocks(value, fields):
    if isinstance(value, list):
        return [clocks(item, fields) for item in value]
    if isinstance(value, dict):
        if value.get("bounds") == "[)" and value.get("unit") == "ns":
            return {"start": iso(value["start"]), "end": iso(int(value["end"]) - 1), "bounds": "[]"}
        return {
            key: iso(item) if key in fields and item is not None else clocks(item, fields)
            for key, item in value.items()
        }
    return value


def _coverage_page(entries, request, caps_map: dict[str, dict]):
    """Build a coverage first page attaching full ``capabilities`` when it fits 18 KB, or per-page capabilities."""
    names = list(dict.fromkeys(key for row in entries for key in row if not key.startswith("_")))
    base_shell = {
        "columns": columns(names),
        "meta": [],
        "total": len(entries),
        "rows": [],
        "nextCursor": None,
    }
    if not entries:
        if fits({**base_shell, "capabilities": caps_map}):
            return {**base_shell, "capabilities": caps_map}
        bounded: dict[str, dict] = {}
        for iid, cap in caps_map.items():
            bounded[iid] = cap
            if not fits({**base_shell, "capabilities": bounded}):
                bounded.pop(iid, None)
                break
        return {**base_shell, "capabilities": bounded}

    first_row = [entries[0].get(name) for name in names]
    first_cursor = str(1) if len(entries) > 1 else None
    if fits({**base_shell, "rows": [first_row], "nextCursor": first_cursor, "capabilities": caps_map}):
        return table_page(entries, request, extra={"capabilities": caps_map})

    page_caps: dict[str, dict] = {}
    result = {**base_shell, "rows": [], "capabilities": page_caps}
    limit = request.get("limit", len(entries))
    for entry in entries[:limit]:
        row = [entry.get(name) for name in names]
        iid = entry.get("instrumentId")
        added_cap = False
        if iid and iid in caps_map and iid not in page_caps:
            page_caps[iid] = caps_map[iid]
            added_cap = True
        result["rows"].append(row)
        if not fits({**result, "nextCursor": str(len(result["rows"]))}):
            result["rows"].pop()
            if added_cap:
                page_caps.pop(iid, None)
            if not result["rows"]:
                if page_caps:
                    page_caps.clear()
                    result["rows"].append(row)
                    if not fits({**result, "nextCursor": str(len(result["rows"]))}):
                        result["rows"].pop()
                        raise MarketError("too_large", t("The first row does not fit a page"))
                else:
                    raise MarketError("too_large", t("The first row does not fit a page"))
            break
    end = len(result["rows"])
    result["nextCursor"] = str(end) if end < len(entries) else None
    return result


def table_page(entries, request, *, extra: dict | None = None):
    start = offset(request)
    names = list(dict.fromkeys(key for row in entries for key in row if not key.startswith("_")))
    result = {
        "columns": columns(names),
        "meta": [],
        "total": len(entries),
        "rows": [],
        "nextCursor": None,
        **(extra or {}),
    }
    for entry in entries[start : start + request.get("limit", len(entries))]:
        result["rows"].append([entry.get(name) for name in names])
        # Measured with the cursor a cut page would carry, so setting it afterwards cannot push the page over.
        if not fits({**result, "nextCursor": str(start + len(result["rows"]))}):
            result["rows"].pop()
            if not result["rows"]:
                raise MarketError("too_large", t("The first row does not fit a page"))
            break
    end = start + len(result["rows"])
    result["nextCursor"] = str(end) if end < len(entries) else None
    return result


class PublicActions(PublicData):
    async def sessions(self, request):
        page = await in_worker(
            calendars.sessions,
            request["calendarId"],
            date.fromisoformat(request["startDate"]),
            date.fromisoformat(request["endDate"]),
        )
        start = offset(request)
        rows = page.pop("sessions")
        end = min(start + request.get("limit", 24), len(rows))
        sessions = []
        for row in rows[start:end]:
            sessions.append(
                {
                    **row,
                    "open": iso(row["open"]),
                    "close": iso(row["close"]),
                    "breaks": [
                        {"start": iso(b["start"]), "end": iso(b["end"])} for b in row["breaks"]
                    ],
                }
            )
        return {**page, "sessions": sessions, "nextCursor": str(end) if end < len(rows) else None}

    async def series(self, request):
        params = {"limit": 48, **request}
        identity = params.pop("instrumentId")
        if params["series"]["instrumentId"] != identity:
            raise MarketError("invalid_input", t("series.instrumentId must match instrumentId"))
        params["instrument"] = {"instrumentId": identity}
        if params.get("end") is not None:
            params["end"] = str(int(params["end"]) + 1)
        return await self.market.data.read(params, encoded=True)

    async def derived_catalog(self, request):
        env = request.get("environment", "production")
        instrument = None
        if request.get("instrumentId"):
            iid = request["instrumentId"]
            instrument = await in_worker(self.by_id, iid)
            if instrument is None:
                instrument = await self.record(iid, environment=env)
        elif request.get("symbol"):
            instrument = await self.record(request["symbol"], environment=env)
        all_items = await in_worker(
            derived.catalog_items,
            self.market,
            instrument=instrument,
            provider=request.get("provider"),
            binding=request.get("binding"),
            query=request.get("query"),
            environment=env,
        )
        start = offset(request)
        limit = request.get("limit", 200)
        page_items = []
        inst_id = instrument["instrumentId"] if instrument is not None else None
        for entry in all_items[start : start + limit]:
            candidate = {
                "instrumentId": inst_id,
                "items": [*page_items, entry],
                "total": len(all_items),
                "nextCursor": str(start + len(page_items) + 1),
            }
            if not fits(candidate):
                if not page_items:
                    raise MarketError("too_large", t("The first row does not fit a page"))
                break
            page_items.append(entry)
        end = start + len(page_items)
        return {
            "instrumentId": inst_id,
            "items": page_items,
            "total": len(all_items),
            "nextCursor": str(end) if end < len(all_items) else None,
        }

    async def _record_for_exact_series(self, entry: dict) -> dict:
        series = entry["series"]
        iid = entry["instrumentId"]
        if (
            series.get("capability") == "derived_value"
            and series.get("provider")
            and series.get("key")
            and derived.is_global_instrument({"instrumentId": iid}, series["provider"], series["key"])
        ):
            return derived.global_instrument_wire(series["provider"], series["key"])
        return await self.record(iid)

    async def terms(self, request):
        entries = request.get("series") or [
            {"instrumentId": symbol} for symbol in request["symbols"]
        ]
        start = offset(request)
        items = []
        stamp = None
        payload_bytes = 0
        for entry in entries[start : start + request.get("limit", 24)]:
            record = await self.record(entry["instrumentId"])
            value = {
                "instruments": [record],
                "allowMissingPrices": request.get("allowMissingPrices", False),
            }
            if request.get("start") or request.get("end"):
                if not (request.get("start") and request.get("end")):
                    raise MarketError(
                        "invalid_input", t("Stock execution materials require start and end")
                    )
                value.update(
                    series=[entry.get("series") or make_series(record, {}).to_dict()],
                    start=str(instant(request["start"], record["calendarId"])),
                    end=str(instant(request["end"], record["calendarId"], inclusive_end=True)),
                )
            page = await self.market.terms.read(value)
            spelling = await in_worker(self.spelling, record)
            item, size = await in_worker(_public_terms, {**page["items"][0], "symbol": spelling})
            payload_bytes += size
            if payload_bytes > TERMS_PAGE_BYTES:
                if not items:
                    raise MarketError("too_large", t("The trading terms exceed one page. Select a shorter period."))
                break
            stamp = page["asOf"]
            items.append(item)
            # Avoid redoing a long history on the next page if another item of
            # this size would not fit. The hard bound above still checks every item.
            if payload_bytes + size > TERMS_PAGE_BYTES:
                break
        end = start + len(items)
        return {
            "items": items,
            "asOf": iso(stamp),
            "nextCursor": str(end) if end < len(entries) else None,
        }

    async def coverage(self, request):
        entries = []
        data = request.get("data")
        extra: dict | None = None
        if request.get("symbols"):
            env = request.get("environment", "production")
            resolved_records: dict[str, dict] = {}
            for symbol in request["symbols"]:
                record = await self.record(symbol, environment=env)
                resolved_records.setdefault(record["instrumentId"], record)
                label = await in_worker(self.spelling, record)
                if data is None or data not in KINDS:
                    params = {"instrument": record, "environment": env}
                    if data:
                        params["capabilities"] = ["ohlcv" if data == "bars" else data]
                    response = await self.market.data.coverage(params)
                    for item in response["items"]:
                        if request.get("timeframe") and request["timeframe"] != item["timeframe"]:
                            continue
                        kind = "bars" if item["capability"] == "ohlcv" else item["capability"]
                        entries.append(
                            {
                                "symbol": label,
                                "instrumentId": record["instrumentId"],
                                "data": kind,
                                **clocks(
                                    item,
                                    {"start", "end", "earliest", "publishedThrough", "retryAt"},
                                ),
                            }
                        )
                if data is None or data in KINDS:
                    info = await self.market.research.describe(
                        {"instruments": [record], "kinds": [data] if data else None}
                    )
                    for row in info["kinds"]:
                        entries.append(
                            {
                                "symbol": label,
                                "instrumentId": record["instrumentId"],
                                "data": row["kind"],
                                **clocks(row, {"start", "end"}),
                            }
                        )
            if offset(request) == 0:
                caps_map = await in_worker(
                    lambda: {
                        iid: capabilities.instrument_coverage_summary(self.market, rec, environment=env)
                        for iid, rec in resolved_records.items()
                    }
                )
                return _coverage_page(entries, request, caps_map)
        elif data == "members":
            info = await self.market.research.describe({"kinds": ["members"]})
            for index in info["indices"]:
                record = index["index"]
                entries.append(
                    {
                        "data": "members",
                        "instrumentId": record["instrumentId"],
                        "symbol": self.spelling(record),
                        "name": record.get("name"),
                        "source": index["source"],
                        "start": local_day(index["start"], record["calendarId"]),
                        "end": local_day(index["end"], record["calendarId"]),
                        "pointInTime": index["pointInTime"],
                        "note": index["note"],
                    }
                )
        else:
            entries = await in_worker(
                library.library,
                self.market,
                {**request, "kind": "ohlcv" if data == "bars" else data},
            )
        return table_page(entries, request, extra=extra)

    async def research(self, request):
        data_kind = request["data"]
        if data_kind in ("sectors", "breadth", "crypto_categories", "crypto_global"):
            return await self._board_research(request)
        fmt = request.get("format", "rows")
        if fmt == "file" and "cursor" in request:
            raise MarketError("invalid_input", t("A file contains the full selection; omit cursor"))
        fin_only = {"metrics", "periodKinds", "scope", "includeRevisions"}
        if fin_only.intersection(request) and data_kind != "financials":
            raise MarketError(
                "invalid_input",
                t("metrics, periodKinds, scope, and includeRevisions apply only to financials"),
            )
        params = {
            k: request[k]
            for k in (
                "market",
                "metrics",
                "periodKinds",
                "scope",
                "includeRevisions",
                "includePrior",
                "pitMode",
                "source",
                "fill",
            )
            if k in request
        }
        params["kind"] = data_kind
        records = [await self.record(s) for s in request.get("symbols", [])]
        if request.get("index"):
            index = await self.record(request["index"]["symbol"])
            if data_kind == "members":
                params["index"] = index
            else:
                records = [record for record, _, _ in await self.selections(request)]
            calendar = index["calendarId"]
        else:
            from .codes import MARKET_CALENDARS

            calendar = records[0]["calendarId"] if records else MARKET_CALENDARS[request["market"]]
        params["instruments"] = records
        for key in ("start", "end", "at", "asOf"):
            text = request.get(key) or (
                (request.get("index") or {}).get("at") if key == "at" else None
            )
            if text:
                params[key] = str(instant(text, calendar, inclusive_end=key == "end"))
        if records:
            params["instrumentWindows"] = {
                record["instrumentId"]: {
                    key: instant(request[key], record["calendarId"], inclusive_end=key == "end")
                    for key in ("start", "end", "at", "asOf")
                    if request.get(key)
                }
                for record in records
            }
        if fmt == "file":
            return await self._research_file(data_kind, request, params)
        params.update(limit=request.get("limit", 1000), cursor=request.get("cursor"))
        page = await self.market.research.read(params)
        lookup = {r["instrumentId"]: r for r in records}
        rows = []
        names = list(page["columns"])
        for values in zip(*page["columns"].values(), strict=True):
            row = dict(zip(names, values, strict=True))
            identity = row.get("instrumentId")
            if identity and identity not in lookup:
                lookup[identity] = self.identity.record(identity)
            record = lookup.get(identity)
            # A member no instrument maps to is named by the code it was listed under.
            row["symbol"] = self.spelling(record) if record else row["code"] if data_kind == "members" else None
            if data_kind == "members":
                row["name"] = record.get("name") if record else None
            zone = record["calendarId"] if record else calendar
            for key in ("exDate", "recordDate", "payDate", "periodEnd", "date", "from", "until"):
                if row.get(key) and str(row[key]).isdigit():
                    if data_kind == "members":
                        row[key] = local_day(int(row[key]) - int(key == "until"), calendar)
                    elif data_kind == "classification":
                        row[key] = local_day(int(row[key]) - int(key == "until"), zone)
                    else:
                        row[key] = local_day(row[key], zone)
            for key in ("from", "until"):
                if key in row:
                    row["start" if key == "from" else "end"] = row.pop(key)
            rows.append(clocks(row, {"knownAt"}))
        fields = (
            list(rows[0])
            if rows
            else [("start" if k == "from" else "end" if k == "until" else k) for k in names]
            + ["symbol"]
        )
        result = {
            "data": data_kind,
            "columns": columns(fields, {"weight": "percent"}),
            "rows": [],
            "nextCursor": page["nextCursor"],
            "total": page["total"],
            "unmapped": page["unmapped"],
            "meta": clocks(page["coverage"], {"start", "end", "retryAt"}),
            "note": page["note"],
        }
        # A row limit is an upper bound. Advance the cursor only past rows actually delivered.
        start = offset(request)
        for row in rows:
            result["rows"].append([row[k] for k in fields])
            if not fits({**result, "nextCursor": str(start + len(result["rows"]))}):
                result["rows"].pop()
                result["nextCursor"] = str(start + len(result["rows"]))
                break
        if not fits(result) or rows and not result["rows"]:
            raise MarketError(
                "too_large", t("Research metadata is too large for a page; narrow the selection")
            )
        return result

    async def _research_file(self, data_kind: str, request: dict, params: dict) -> dict:
        """Materialize full research query as one deterministic Parquet file with ``talyx.research.meta``."""
        import pyarrow as pa

        from .research import COLUMNS

        page = await self.market.research.read({**params, "_allRows": True})
        raw_rows = page["rows"]

        def _build_table() -> pa.Table:
            if data_kind == "financials":
                schema = pa.schema([
                    ("instrumentId", pa.string()),
                    ("sourceId", pa.string()),
                    ("metric", pa.string()),
                    ("periodEnd", pa.int64()),
                    ("periodKind", pa.string()),
                    ("value", pa.float64()),
                    ("unit", pa.string()),
                    ("currency", pa.string()),
                    ("knownAt", pa.int64()),
                    ("revision", pa.int64()),
                    ("scope", pa.string()),
                ])
                ordered = sorted(
                    raw_rows,
                    key=lambda r: (
                        str(r.get("instrumentId") or ""),
                        str(r.get("metric") or ""),
                        int(r["periodEnd"]),
                        str(r.get("periodKind") or ""),
                        int(r["knownAt"]),
                        int(r.get("revision") or 0),
                        str(r.get("_sourceId") or r.get("sourceId") or ""),
                    ),
                )
                if ordered:
                    tbl = pa.table({
                        "instrumentId": pa.array([str(r.get("instrumentId") or "") for r in ordered], type=pa.string()),
                        "sourceId": pa.array([str(r.get("_sourceId") or r.get("sourceId") or "") for r in ordered], type=pa.string()),
                        "metric": pa.array([str(r["metric"]) for r in ordered], type=pa.string()),
                        "periodEnd": pa.array([int(r["periodEnd"]) for r in ordered], type=pa.int64()),
                        "periodKind": pa.array([str(r["periodKind"]) for r in ordered], type=pa.string()),
                        "value": pa.array([float(r["value"]) for r in ordered], type=pa.float64()),
                        "unit": pa.array([None if r.get("unit") is None else str(r["unit"]) for r in ordered], type=pa.string()),
                        "currency": pa.array([None if r.get("currency") is None else str(r["currency"]) for r in ordered], type=pa.string()),
                        "knownAt": pa.array([int(r["knownAt"]) for r in ordered], type=pa.int64()),
                        "revision": pa.array([int(r.get("revision") or 0) for r in ordered], type=pa.int64()),
                        "scope": pa.array([str(r.get("scope") or "standard") for r in ordered], type=pa.string()),
                    }, schema=schema)
                else:
                    tbl = schema.empty_table()
            elif data_kind == "shares":
                schema = pa.schema([
                    ("instrumentId", pa.string()),
                    ("sourceId", pa.string()),
                    ("date", pa.int64()),
                    ("shares", pa.float64()),
                    ("kind", pa.string()),
                    ("knownAt", pa.int64()),
                ])
                ordered = sorted(
                    raw_rows,
                    key=lambda r: (
                        str(r.get("instrumentId") or ""),
                        int(r["date"]),
                        str(r.get("kind") or ""),
                        int(r["knownAt"]),
                        str(r.get("_sourceId") or r.get("sourceId") or ""),
                    ),
                )
                if ordered:
                    tbl = pa.table({
                        "instrumentId": pa.array([str(r.get("instrumentId") or "") for r in ordered], type=pa.string()),
                        "sourceId": pa.array([str(r.get("_sourceId") or r.get("sourceId") or "") for r in ordered], type=pa.string()),
                        "date": pa.array([int(r["date"]) for r in ordered], type=pa.int64()),
                        "shares": pa.array([float(r["shares"]) for r in ordered], type=pa.float64()),
                        "kind": pa.array([str(r.get("kind") or "total") for r in ordered], type=pa.string()),
                        "knownAt": pa.array([int(r["knownAt"]) for r in ordered], type=pa.int64()),
                    }, schema=schema)
                else:
                    tbl = schema.empty_table()
            else:
                col_names = list(COLUMNS[data_kind])
                if raw_rows:
                    tbl = pa.table({
                        col: pa.array([None if r.get(col) is None else str(r.get(col)) for r in raw_rows], type=pa.string())
                        for col in col_names
                    })
                else:
                    tbl = pa.schema([(col, pa.string()) for col in col_names]).empty_table()

            meta_payload = {
                "data": data_kind,
                "pitMode": request.get("pitMode") if data_kind == "shares" else (request.get("pitMode") or "strict"),
                "scope": request.get("scope")
                or ("all" if any(str(m).startswith("raw:") for m in (request.get("metrics") or ())) else "standard"),
                "includeRevisions": bool(request.get("includeRevisions", False)),
                "includePrior": bool(request.get("includePrior", False)),
                "unmapped": page["unmapped"],
                "note": page["note"],
                "coverage": page["coverage"],
            }
            kv = {**(tbl.schema.metadata or {}), b"talyx.research.meta": orjson.dumps(meta_payload)}
            return tbl.replace_schema_metadata(kv)

        tbl = await in_worker(_build_table)
        ref = await self.market.handoff.table(tbl, f"research-{data_kind}")
        return {
            "file": {"path": ref["path"], "sha256": ref["sha256"], "bytes": ref["bytes"]},
            "columns": columns(tbl.column_names),
            "total": tbl.num_rows,
            "data": data_kind,
            "unmapped": page["unmapped"],
            "note": page["note"],
        }

    async def _board_research(self, request):
        """Public AI parity read for board sectors (+ constituents), market breadth, crypto categories & global."""
        data_kind = request["data"]
        market = request.get("market") or ("crypto" if data_kind.startswith("crypto_") else "CN")
        note = None
        entries: list[dict] = []
        if data_kind == "sectors":
            board_kind = request.get("boardKind") or "industry"
            sector_target = request.get("sector")
            if sector_target and sector_target.startswith("sina:") and board_kind == "industry":
                if request.get("at") is not None or request.get("asOf") is not None:
                    raise MarketError("invalid_input", "新浪行业成份仅支持当前快照")
                from .sina_industry import members
                note = sector_target[5:]
                entries = await members(self.market.egress, note)
            elif sector_target:
                res = await self.market.board.sector_constituents(sector_target, board_kind=board_kind)
                entries = res.get("constituents") or []
                note = res.get("sectorName") or sector_target
            else:
                res = await self.market.board.cn_sectors(kind=board_kind)
                entries = res.get("boards") or []
                note = f"CN {board_kind} sectors"
        elif data_kind == "breadth":
            res = await self.market.board.market_breadth(market)
            entries = [res] if isinstance(res, dict) else []
            note = res.get("note") if isinstance(res, dict) else None
        elif data_kind == "crypto_categories":
            res = await self.market.board.crypto_categories()
            entries = res.get("categories") or []
            note = res.get("attribution")
        elif data_kind == "crypto_global":
            res = await self.market.board.crypto_global()
            entries = [res] if isinstance(res, dict) else []
            note = res.get("attribution") if isinstance(res, dict) else None
        page = table_page(entries, request)
        return {
            **page,
            "data": data_kind,
            "unmapped": 0,
            "note": note,
        }

    async def quotes(self, request):
        start = offset(request)
        symbols = request["symbols"][start : start + request.get("limit", 24)]
        records = [
            await self.record(s, environment=request.get("environment", "production"))
            for s in symbols
        ]
        page = await self.market.quotes.current(
            {
                "instruments": records,
                **{k: request[k] for k in ("basis", "environment") if k in request},
            }
        )
        for item, record in zip(page["items"], records, strict=True):
            item["symbol"] = self.spelling(record)
            quote = item["quote"]
            if quote is not None:
                quote = item["quote"] = dict(quote)
                quote["changePct"] = quote.pop("changePercent")
                quote["fieldAsOf"] = {key: iso(t) for key, t in quote["fieldAsOf"].items()}
        end = start + len(records)
        return {
            **clocks(page, {"receivedAt", "asOf", "retryAt"}),
            "nextCursor": str(end) if end < len(request["symbols"]) else None,
        }

    async def option_chain(self, request):
        record = await self.record(
            request["symbol"], environment=request.get("environment", "production")
        )
        result = await self.market.quotes.option_chain(
            {
                "venueId": record["venueId"],
                "underlying": record.get("base") or record["symbol"],
                "environment": request.get("environment", "production"),
                "expiry": str(instant(request["expiry"], record["calendarId"]))
                if request.get("expiry")
                else None,
                "limit": request.get("limit", 24),
                "cursor": request.get("cursor"),
            }
        )
        for row in result["rows"]:
            instrument = row["instrument"]
            row.update(
                symbol=self.spelling(instrument),
                instrumentId=instrument["instrumentId"],
                asOf={key: iso(stamp) for key, stamp in row["asOf"].items()},
            )
        return {
            **result,
            "asOf": iso(result["asOf"]),
            "expiries": [iso(x) for x in result["expiries"]],
        }

    async def fetch_request(self, request):
        data = request.get("data")
        if request.get("series"):
            if data is not None:
                raise MarketError("invalid_input", t("Exact series already specify the data to fetch"))
            targets = []
            data = []
            for entry in request["series"]:
                record = await self._record_for_exact_series(entry)
                series = entry["series"]
                kind = {
                    "kind": "bars" if series["capability"] == "ohlcv" else series["capability"],
                    "timeframe": series["timeframe"],
                    "priceBasis": series["priceBasis"],
                }
                if series["capability"] == "derived_value":
                    kind["provider"] = series.get("provider")
                    kind["key"] = series.get("key")
                targets.append({"instrument": record, "kinds": [kind]})
                if kind not in data:
                    data.append(kind)
        elif "market" in request and request["market"] is not None:
            targets = [{"market": request["market"], "includeInactive": bool(request.get("includeInactive", False))}]
        elif "index" in request and request["index"] is not None:
            index = request["index"]
            record = await self.record(index["symbol"])
            targets = [{"index": record}]
            if index.get("at"):
                at = instant(index["at"], record["calendarId"])
                targets[0].update(membersFrom=str(at), membersUntil=str(at + 1))
        else:
            targets = [
                {
                    "instrument": await self.record(
                        s, environment=request.get("environment", "production")
                    )
                }
                for s in request["symbols"]
            ]
        if not data:
            raise MarketError("invalid_input", t("Supply data to download, or exact series"))
        params = {
            "targets": targets,
            "kinds": data,
            "billing": request.get("billing", "free"),
            "environment": request.get("environment", "production"),
        }
        for k in ("start", "end"):
            if request.get(k):
                text = request[k]
                params[k] = (
                    text
                    if len(text) == 10
                    else str(instant(text, "24_7", inclusive_end=k == "end"))
                )
        for k in ("maxCostUsd", "source", "pitMode", "replaceSource"):
            if request.get(k) is not None:
                params[k] = request[k]
        public_fields = (
            "symbols", "index", "series", "market", "includeInactive", "data",
            "start", "end", "billing", "maxCostUsd", "source", "pitMode", "replaceSource", "environment",
        )
        params["_publicRequest"] = {k: request[k] for k in public_fields if k in request and request[k] is not None}
        return params

    async def fetch(self, request, call):
        params = await self.fetch_request(request)
        return await self.market.jobs.fetch(params, workspace_id=call.workspace_id, progress=call.progress)

    async def estimate_fetch(self, request, call):
        params = await self.fetch_request(request)
        jobs = self.market.jobs
        job = await jobs.prepare(params, jobs.key(params), workspace_id=call.workspace_id, allow_fetch=False)
        est = await jobs.estimate(job, include_cost=bool(request.get("includeCost", True)))
        est_items = job._estimated_items
        items_count = est_items if est_items is not None else len(job.record["items"])
        return {**est, "folder": str(self.market.root), "items": items_count,
                "unmappedMembers": job.record["unmappedMembers"], "failures": job.record["expansionFailures"][:20]}

    async def downloads(self, request, workspace_id):
        op = request["operation"]
        jobs = self.market.jobs
        if op["op"] == "list":
            records = jobs.list(workspace_id)
            start = offset(op)
            summaries = []
            for record in records[start:start + op.get("limit", 24)]:
                row = jobs.summary(record)
                if not fits({"jobs": [*summaries, row], "nextCursor": str(len(records))}):
                    break
                summaries.append(row)
            if not summaries and start < len(records):
                raise MarketError("too_large", t("Download summary exceeds the page size"))
            end = start + len(summaries)
            return {"jobs": summaries, "nextCursor": str(end) if end < len(records) else None}
        return await jobs.control(
            op["op"],
            op["jobId"],
            workspace_id,
            max_cost_usd=op.get("maxCostUsd"),
        )

    async def export(self, request, call):
        selections = []
        if request.get("series"):
            if request.get("data") or request.get("timeframe"):
                raise MarketError(
                    "invalid_input", t("Exact series already specify the data and timeframe")
                )
            for entry in request["series"]:
                record = await self._record_for_exact_series(entry)
                calendar = record["calendarId"]
                selections.append(
                    {
                        "instrument": record,
                        "series": entry["series"],
                        "start": instant(request.get("start"), calendar),
                        "end": instant(request.get("end"), calendar, inclusive_end=True),
                    }
                )
        elif request.get("data") in KINDS:
            instruments = [await self.record(symbol) for symbol in request.get("symbols", [])]
            if request.get("index") and request["data"] == "members":
                record = await self.record(request["index"]["symbol"])
                selections.append({"research": "members", "index": record})
            else:
                records = instruments or [r for r, _, _ in await self.selections(request)]
                selections.append({"research": request["data"], "instruments": records})
        else:
            for record, lo, hi in await self.selections(request):
                selections.append(
                    {
                        "instrument": record,
                        "series": make_series(record, request).to_dict(),
                        "start": lo,
                        "end": hi,
                    }
                )
        params = {
            key: request[key]
            for key in ("format", "fill", "allowEmpty", "destination", "environment", "adjustment")
            if key in request
        }
        params["selections"] = selections
        if request.get("data") in KINDS and selections:
            selected = selections[0]
            instruments = selected.get("instruments") or []
            record = selected.get("index") or (instruments[0] if instruments else None)
            calendar = record["calendarId"] if record else "24_7"
            for key in ("start", "end"):
                if request.get(key):
                    params[key] = str(
                        instant(request[key], calendar, inclusive_end=key == "end")
                    )
        return await self.market.exports.export(
            params, workspace_id=call.workspace_id, progress=call.progress
        )
