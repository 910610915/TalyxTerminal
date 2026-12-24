"""Research read, PIT filtering, market-wide classification snapshots, and describe helpers."""

from __future__ import annotations

import asyncio
from typing import Any

from talyx_sdk.i18n import t

from ..common import DAY_NS, MarketError, now_ns, ns_of_date
from ..data import READ_REQUEST_LIMIT
from ..financials_norm import market_timezone
from ..routing import in_worker
from .history import (
    _day,
    _snapshot_index,
    _snapshot_known,
    _text,
    classification_history,
    code_at,
    snapshot_days,
    weighted_members,
)
from .storage import (
    COLUMNS,
    FINANCIALS_AWAIT_LIMIT_SECONDS,
    KINDS,
    MULTI_SOURCE_KINDS,
    STORED,
    apply_recomputed_eps_yoy,
    doc_filing_date_mode,
    effective_pit_mode,
    row_scope_of,
)


def filter_with_prior_shares(
    rows: list[dict[str, Any]],
    start: int | None,
    end: int | None,
    *,
    include_prior: bool,
) -> list[dict[str, Any]]:
    bounded = [r for r in rows if end is None or int(r["date"]) < end]
    if start is None:
        return bounded
    in_window = [r for r in bounded if int(r["date"]) >= start]
    if not include_prior:
        return in_window
    best_known_prior_by_kind: dict[str, dict[str, Any]] = {}
    late_filed_prior: list[dict[str, Any]] = []
    for r in bounded:
        dt = int(r["date"])
        if dt >= start:
            continue
        known_at = int(r["knownAt"])
        if known_at > start:
            # Filed after window start: becomes visible inside [start, end), must not displace Day-1 baseline.
            late_filed_prior.append(r)
            continue
        k = str(r.get("kind") or "total")
        prev = best_known_prior_by_kind.get(k)
        if prev is None or (dt, known_at) > (int(prev["date"]), int(prev["knownAt"])):
            best_known_prior_by_kind[k] = r
    if not best_known_prior_by_kind and not late_filed_prior:
        return in_window
    combined = [*best_known_prior_by_kind.values(), *late_filed_prior, *in_window]
    combined.sort(key=lambda r: (int(r["date"]), int(r["knownAt"]), str(r.get("kind") or "")))
    return combined


def filter_with_prior_financials(
    rows: list[dict[str, Any]],
    start: int | None,
    end: int | None,
    *,
    include_prior: bool,
) -> list[dict[str, Any]]:
    bounded = [r for r in rows if end is None or int(r["periodEnd"]) < end]
    if start is None:
        return bounded
    in_window = [r for r in bounded if int(r["periodEnd"]) >= start]
    if not include_prior:
        return in_window
    max_known_prior_end: dict[tuple[str, str], int] = {}
    known_prior_candidates: list[dict[str, Any]] = []
    late_filed_prior: list[dict[str, Any]] = []
    for r in bounded:
        p_end = int(r["periodEnd"])
        if p_end >= start:
            continue
        if int(r["knownAt"]) > start:
            late_filed_prior.append(r)
            continue
        known_prior_candidates.append(r)
        key = (str(r["metric"]), str(r["periodKind"]))
        if key not in max_known_prior_end or p_end > max_known_prior_end[key]:
            max_known_prior_end[key] = p_end
    if not max_known_prior_end and not late_filed_prior:
        return in_window
    prior_kept = [
        r for r in known_prior_candidates
        if int(r["periodEnd"]) == max_known_prior_end[(str(r["metric"]), str(r["periodKind"]))]
    ]
    return [*prior_kept, *late_filed_prior, *in_window]


def market_sources(research, market: str, kind: str) -> list[str]:
    """The ranked sources that answer a whole market's ``kind`` on a date in one request."""
    probe = {"identityVersion": 2, "venueId": market, "assetClass": "equity", "marketType": "spot"}
    return [
        sid
        for sid, _row in research.market.registry.rank(probe, kind, history=False)
        if hasattr(research.market.registry.entry(sid).source, "research_market")
    ]


async def market_doc(research, market: str, kind: str, at: int, *, fill: bool = True) -> dict | None:
    key = f"market-{market}-{_day(at)}"
    doc = research.documents[kind].read(key)
    if doc is not None or not fill:
        return doc
    sources = market_sources(research, market, kind)
    if not sources:
        raise MarketError(
            "unsupported",
            t("No configured source gives {kind} for the whole {market} market", kind=kind, market=market),
        )
    async with research._locks.setdefault((key, kind, ""), asyncio.Lock()):
        doc = research.documents[kind].read(key)
        if doc is None:
            found = await research.market.registry.call(
                sources[0], "research_market", market, kind, ns_of_date(_day(at))
            )
            doc = {"source": sources[0], "fetchedAt": now_ns(), "rows": found, "revision": 1}
            await in_worker(research.documents[kind].write, key, doc)
    return doc


def classification_days(instrument: dict, start: int | None, end: int | None) -> list[int]:
    last = min(end, now_ns()) if end is not None else now_ns()
    if start is None:
        return [last]
    listed = instrument.get("listedFrom")
    delisted = instrument.get("delistedAt")
    first = int(listed) - 92 * DAY_NS if listed else None
    return [
        day
        for day in snapshot_days(start, last)
        if (first is None or day >= first) and (delisted is None or day <= int(delisted))
    ]


async def _market_rows(
    research,
    market: str,
    kind: str,
    at: int | None,
    as_of: int | None,
    fill: bool,
    coverage: list,
) -> tuple[list[dict], int]:
    if kind != "classification" or at is None:
        raise MarketError("invalid_input", t("A market-wide read is for classification at a date (at)"))
    doc, problem = None, None
    try:
        doc = await market_doc(research, market, kind, at, fill=fill)
    except MarketError as exc:
        problem = exc.problem()
    coverage.append({
        "instrumentId": f"market:{market}",
        "start": str(at) if doc else None,
        "end": str(at) if doc else None,
        "source": research.market.source_ref(doc["source"]) if doc else None,
        "problem": problem,
        "revision": int(doc.get("revision") or 0) if doc else 0,
        "identityRevision": research.market.identity.identity_revision(market),
    })
    rows, unmapped = [], 0
    for row in (doc or {}).get("rows", []):
        if as_of is not None and int(row["knownAt"]) > as_of:
            continue
        instrument_id = research.market.identity.find_code(market, row["stock"], at)
        unmapped += instrument_id is None
        rows.append({"instrumentId": instrument_id, **{k: v for k, v in row.items() if k != "stock"}})
    return rows, unmapped


async def _classification_history(
    research,
    instrument: dict,
    fill: bool,
    coverage: list,
    as_of: int | None,
    start: int | None,
    end: int | None,
    at: int | None,
) -> list[dict]:
    market = instrument["venueId"]
    days = [at] if at is not None else classification_days(instrument, start, end)
    missing = [day for day in days if research.documents["classification"].read(f"market-{market}-{_day(day)}") is None]
    if fill and len(missing) > READ_REQUEST_LIMIT:
        raise MarketError(
            "fill_too_large",
            t(
                "{missing} dates of {market} classification are not stored yet; fetch them first (a download job)",
                missing=len(missing),
                market=market,
            ),
        )
    problem, docs = None, []
    for day in days:
        try:
            docs.append((day, await market_doc(research, market, "classification", day, fill=fill)))
        except MarketError as exc:
            if exc.code == "invalid_input":
                raise
            problem = exc.problem()
            docs.append((day, None))
    have = [day for day, doc in docs if doc is not None]
    source = next((doc["source"] for _day_, doc in docs if doc is not None), None)
    coverage.append({
        "instrumentId": instrument["instrumentId"],
        "start": str(have[0]) if have else None,
        "end": str(have[-1]) if have else None,
        "source": research.market.source_ref(source) if source else None,
        "problem": problem,
        "revision": sum(doc["revision"] for _day_, doc in docs if doc is not None),
        "identityRevision": research.market.identity.identity_revision(market),
    })
    codes = await in_worker(research.market.identity.codes, instrument["instrumentId"])
    snapshots = [(day, code_at(codes, day), doc) for day, doc in docs if doc is not None]
    rows = classification_history([
        (_snapshot_known(doc), (_snapshot_index(doc).get(code) if code else None))
        for _day_, code, doc in snapshots
    ])
    if as_of is not None:
        rows = [row for row in rows if int(row["knownAt"]) <= as_of]
    return [{"instrumentId": instrument["instrumentId"], **row} for row in rows]


def _daily_key(research, instrument: dict):
    from vocabulary.instruments import MarketInstrument, ohlcv_series

    series = ohlcv_series(MarketInstrument.from_wire(instrument), "1d")
    return research.market.data.plan(instrument, series, None, local_only=True).key


async def _load_doc(
    research,
    instrument: dict,
    kind: str,
    fill: bool,
    environment: str,
    coverage: list,
    start: int | None = None,
    end: int | None = None,
    *,
    pit_mode: str | None = None,
    source: str | None = None,
) -> dict | None:
    problem = None
    resolved_source: str | None = None
    eff_pit = effective_pit_mode(kind, pit_mode, explicit_source=source)
    try:
        if source is not None:
            if fill:
                resolved_source = research.source_for(instrument, kind, pit_mode=eff_pit, source=source)
            else:
                # Offline read (fill='none') must still read already-stored data from disabled sources,
                # while enforcing PIT compatibility against declared coverage when present.
                resolved_source = source
                if source in research.market.registry.entries:
                    cov_row = research.market.registry.row(source, instrument, kind)
                    if cov_row is not None:
                        research._check_source_pit_compatibility(source, instrument, kind, cov_row, eff_pit)
        elif fill:
            resolved_source = research.source_for(instrument, kind, pit_mode=eff_pit)
    except MarketError as exc:
        if exc.code in ("invalid_input", "not_found", "unsupported"):
            raise
        problem = exc.problem()

    doc = research.stored(
        instrument["instrumentId"],
        kind,
        source=resolved_source if (source is not None or resolved_source is not None) else None,
        pit_mode=eff_pit if kind in MULTI_SOURCE_KINDS else None,
    )
    if doc is None and not fill and source is None and kind in MULTI_SOURCE_KINDS:
        doc = research.stored(instrument["instrumentId"], kind, pit_mode=eff_pit)

    parts_of = (
        getattr(research.market.registry.entry(resolved_source).source, "research_parts", None)
        if (resolved_source is not None and resolved_source in research.market.registry.entries)
        else None
    )
    in_parts = False
    if parts_of is not None and resolved_source is not None and fill:
        target = research.market.data.target(instrument, environment, resolved_source)
        in_parts = parts_of(resolved_source, target, kind, start, end) is not None
    now = now_ns()
    target_end = end if end is not None else now
    needs_cooldown_refresh = (
        kind in MULTI_SOURCE_KINDS
        and not in_parts
        and doc is not None
        and fill
        and int(doc.get("fetchedAt") or 0) < target_end
        and (now - int(doc.get("fetchedAt") or 0)) >= DAY_NS
    )
    if (doc is None or in_parts or needs_cooldown_refresh) and fill:
        try:
            doc = await research.ensure(
                instrument,
                kind,
                environment,
                refresh=needs_cooldown_refresh,
                start=start,
                end=end,
                pit_mode=eff_pit,
                source=source,
            )
        except MarketError as exc:
            # Re-raise auth/entitlement errors immediately so a batch never fails item 1 with
            # forbidden and silently switches sources on item 2..N.
            if exc.code in ("invalid_input", "fill_too_large", "forbidden", "unauthorized"):
                raise
            problem = exc.problem()

    # Non-1-RMB par shares fallback: in statutory_lag mode without an explicit source, if the
    # preferred statutory-lag source (e.g. Eastmoney rejecting SHARE_CAPITAL) has empty rows=[],
    # fall back to the next compliant source with data (e.g. BaoStock pointInTime=True).
    # Never triggered after forbidden/unauthorized/source errors.
    if (
        kind == "shares"
        and eff_pit == "statutory_lag"
        and source is None
        and problem is None
        and not (doc and doc.get("rows"))
    ):
        ranked_alts = [
            sid
            for sid, _row in research.market.registry.rank(
                instrument, kind, history=False, pit_mode=eff_pit
            )
            if sid != resolved_source
        ]
        fallback_doc: dict | None = None
        for alt_sid in ranked_alts:
            alt_doc = research.stored(
                instrument["instrumentId"],
                kind,
                source=alt_sid,
                pit_mode=eff_pit,
            )
            if alt_doc is not None and alt_doc.get("rows"):
                fallback_doc = alt_doc
                resolved_source = alt_sid
                break
            if fill:
                try:
                    alt_doc = await research.ensure(
                        instrument,
                        kind,
                        environment,
                        start=start,
                        end=end,
                        pit_mode=eff_pit,
                        source=alt_sid,
                    )
                except MarketError as exc:
                    if exc.code in ("invalid_input", "fill_too_large", "forbidden", "unauthorized"):
                        raise
                    continue
                if alt_doc is not None and alt_doc.get("rows"):
                    fallback_doc = alt_doc
                    resolved_source = alt_sid
                    break
        if fallback_doc is None:
            stored_alt = research.stored(
                instrument["instrumentId"],
                kind,
                source=None,
                pit_mode=eff_pit,
            )
            if stored_alt is not None and stored_alt.get("rows"):
                fallback_doc = stored_alt
                resolved_source = stored_alt.get("source")
        if fallback_doc is not None:
            doc = fallback_doc

    doc_source_id = doc.get("source") if doc else resolved_source
    source_ref = research.market.source_ref(doc_source_id) if doc_source_id else None
    times = []
    if doc:
        for row in doc["rows"]:
            for name in ("knownAt", "from", "date", "periodEnd", "exDate"):
                if row.get(name):
                    times.append(int(row[name]))
                    break
    cov_item: dict[str, Any] = {
        "instrumentId": instrument["instrumentId"],
        "start": str(min(times)) if times else None,
        "end": str(max(times)) if times else None,
        "source": source_ref,
        "problem": problem,
        "revision": int(doc.get("revision") or 0) if doc else 0,
        "identityRevision": research.market.identity.identity_revision(instrument["venueId"]),
    }
    if kind in MULTI_SOURCE_KINDS:
        cov_row = (
            research.market.registry.row(doc_source_id, instrument, kind)
            if (doc_source_id and doc_source_id in research.market.registry.entries)
            else {}
        ) or {}
        has_data = bool(doc and (doc.get("rows") or doc.get("rawRowCount")))
        is_pit = (
            bool(doc.get("pointInTime", cov_row.get("pointInTime", True)))
            if has_data and doc is not None
            else bool(cov_row.get("pointInTime", False))
        )
        cov_item.update({
            "sourceId": doc_source_id,
            "pointInTime": is_pit,
            "filingDateMode": (
                doc_filing_date_mode(doc, kind=kind, registry=research.market.registry)
                if (has_data and doc is not None)
                else None
            ),
        })
        if kind == "financials":
            dropped_meta = (doc.get("droppedMissingKnownAt") if doc else None) or {}
            cov_item.update({
                "reportingCadence": str(doc.get("reportingCadence") or "quarterly") if doc else "quarterly",
                "functionalCurrency": doc.get("functionalCurrency") if doc else None,
                "droppedMissingKnownAtCount": int(dropped_meta.get("count") or 0),
                "adrGuard": bool(doc.get("adrGuard", False)) if doc else False,
            })
    coverage.append(cov_item)
    return doc


async def _load_rows(
    research,
    instrument: dict,
    kind: str,
    value: dict,
    fill: bool,
    environment: str,
    coverage: list,
    as_of: int | None,
    start: int | None,
    end: int | None,
    at: int | None,
    *,
    pit_mode: str | None = None,
    source: str | None = None,
    include_prior: bool = False,
) -> list[dict]:
    instrument_id = instrument["instrumentId"]
    if kind in ("actions", "factors"):
        if fill and instrument["identityVersion"] == 2:
            await research.fetch(instrument, {"kind": kind}, start, end, environment)
        doc = research.market.actions.read(instrument_id)
        revision = doc["revision"]
        if kind == "factors":
            pointer = await in_worker(research.market.store.pointer, _daily_key(research, instrument))
            revision = max(revision, pointer["revision"] if pointer else 0)
        coverage.append({
            "instrumentId": instrument_id,
            "start": str(doc["spans"][0][0]) if doc["spans"] else None,
            "end": str(doc["spans"][-1][1]) if doc["spans"] else None,
            "source": research.market.source_ref(doc["source"]) if doc["source"] else None,
            "problem": None,
            "revision": revision,
            "identityRevision": research.market.identity.identity_revision(instrument["venueId"]),
        })
        out = []
        prior_cash_div: tuple[int, dict[str, Any]] | None = None
        for row in doc["rows"]:
            ex = int(row["exDate"])
            if end is not None and ex >= end:
                continue
            known = int(row.get("knownAt") or ex)
            if as_of is not None and known > as_of:
                continue
            if kind == "actions" and row["kind"] != "factor":
                item = {
                    "instrumentId": instrument_id,
                    "exDate": str(ex),
                    "kind": row["kind"],
                    "ratio": row.get("ratio"),
                    "amount": row.get("amount"),
                    "currency": row.get("currency"),
                    "recordDate": row.get("recordDate"),
                    "payDate": row.get("payDate"),
                    "knownAt": str(known),
                    "sourceId": row.get("sourceId"),
                }
                if start is not None and ex < start:
                    if not include_prior:
                        continue
                    if row["kind"] == "split":
                        out.append(item)
                    elif row["kind"] == "cash_dividend":
                        if prior_cash_div is None or ex >= prior_cash_div[0]:
                            prior_cash_div = (ex, item)
                else:
                    out.append(item)
        if prior_cash_div is not None:
            out.append(prior_cash_div[1])
            out.sort(key=lambda r: (int(r["exDate"]), str(r.get("kind") or "")))
        if kind == "factors":
            daily = _daily_key(research, instrument)
            times, ratios, dividends = await in_worker(
                research.market.actions.factors,
                instrument_id,
                daily,
                instrument["calendarId"],
                start - 1 if start is not None else None,
                end,
            )
            given = {int(row["exDate"]) for row in doc["rows"] if row["kind"] == "factor"}
            known_at: dict[int, int] = {}
            for row in doc["rows"]:
                day = int(row["exDate"])
                known_at[day] = max(known_at.get(day, day), int(row.get("knownAt") or day))
            for ex, ratio, dividend in zip(times.tolist(), ratios.tolist(), dividends.tolist(), strict=True):
                if (start is not None and ex < start) or (end is not None and ex >= end):
                    continue
                known = known_at[ex]
                if as_of is not None and known > as_of:
                    continue
                out.append({
                    "instrumentId": instrument_id,
                    "exDate": str(ex),
                    "splitFactor": _text(ratio),
                    "dividendFactor": _text(dividend),
                    "knownAt": str(known),
                    "basis": "source" if ex in given else "computed",
                })
        return out
    if (
        kind == "classification"
        and (start is not None or end is not None or at is not None)
        and instrument["identityVersion"] == 2
        and market_sources(research, instrument["venueId"], kind)
    ):
        return await _classification_history(research, instrument, fill, coverage, as_of, start, end, at)

    doc = await _load_doc(
        research, instrument, kind, fill, environment, coverage, start, end, pit_mode=pit_mode, source=source
    )
    if doc is None:
        return []
    if kind == "financials":
        metrics_list = list(value.get("metrics") or [])
        metrics_set = set(metrics_list)
        kinds_set = set(value.get("periodKinds") or [])
        explicit_scope = value.get("scope")
        if explicit_scope is None:
            effective_scope = "all" if any(m.startswith("raw:") for m in metrics_list) else "standard"
        else:
            effective_scope = explicit_scope

        rows: list[dict] = []
        if effective_scope in ("standard", "all"):
            std_rows = [dict(r) for r in doc["rows"] if row_scope_of(r) == "standard"]
            if doc.get("epsQuarterBase") and (not metrics_set or "eps_yoy" in metrics_set):
                tz_name = market_timezone(str(instrument.get("venueId") or ""))
                std_rows = apply_recomputed_eps_yoy(
                    std_rows, doc, market=research.market, instrument_id=instrument_id, tz_name=tz_name
                )
            rows.extend(std_rows)
        if effective_scope in ("raw", "all"):
            rows.extend(await in_worker(research.read_raw_rows, instrument_id, doc))

        if as_of is not None:
            rows = [row for row in rows if int(row["knownAt"]) <= as_of]

        filtered: list[dict] = []
        for row in rows:
            row_scope = row_scope_of(row)
            if effective_scope != "all" and row_scope != effective_scope:
                continue
            if metrics_set and row["metric"] not in metrics_set:
                continue
            if kinds_set and row["periodKind"] not in kinds_set:
                continue
            row["scope"] = row_scope
            filtered.append(row)

        filtered = filter_with_prior_financials(filtered, start, end, include_prior=include_prior)

        include_revisions = bool(value.get("includeRevisions", False))
        if include_revisions:
            rows = sorted(
                filtered,
                key=lambda r: (
                    r["metric"],
                    int(r["periodEnd"]),
                    r["periodKind"],
                    int(r["knownAt"]),
                    int(r.get("revision") or 0),
                ),
            )
        else:
            latest: dict[tuple, dict] = {}
            for row in sorted(filtered, key=lambda r: (int(r["knownAt"]), int(r.get("revision") or 0))):
                latest[(row["metric"], row["periodEnd"], row["periodKind"])] = row
            rows = sorted(latest.values(), key=lambda r: (r["metric"], int(r["periodEnd"]), r["periodKind"]))
        doc_src = str(doc.get("source") or "")
        return [{"instrumentId": instrument_id, "_sourceId": doc_src, **row} for row in rows]

    rows = [dict(row) for row in doc["rows"]]
    if as_of is not None:
        rows = [row for row in rows if int(row["knownAt"]) <= as_of]
    if kind == "classification":
        if at is not None:
            rows = [
                row
                for row in rows
                if (row["from"] is None or int(row["from"]) <= at)
                and (row["until"] is None or at < int(row["until"]))
            ]
    elif kind == "shares":
        rows = filter_with_prior_shares(rows, start, end, include_prior=include_prior)
        doc_src = str(doc.get("source") or "")
        return [{"instrumentId": instrument_id, "_sourceId": doc_src, **row} for row in rows]
    elif kind in ("market_cap", "earnings_dates"):
        if start is not None:
            rows = [row for row in rows if int(row["date"]) >= start]
        if end is not None:
            rows = [row for row in rows if int(row["date"]) < end]
    return [{"instrumentId": instrument_id, **row} for row in rows]


async def read_research(research, value: dict) -> dict:
    kind = value["kind"]
    fill = value.get("fill", "await") == "await"
    environment = value.get("environment", "production")
    explicit_source = value.get("source")
    raw_pit_mode = value.get("pitMode")
    pit_mode = effective_pit_mode(kind, raw_pit_mode, explicit_source=explicit_source)
    include_prior = bool(value.get("includePrior", False))
    as_of = int(value["asOf"]) if value.get("asOf") else None
    at = int(value["at"]) if value.get("at") else None
    start = int(value["start"]) if value.get("start") else None
    end = int(value["end"]) if value.get("end") else None
    limit = int(value.get("limit", 1000))
    offset = int(value["cursor"]) if value.get("cursor") else 0
    rows: list[dict] = []
    coverage: list[dict] = []
    unmapped, note = 0, None
    if kind == "members":
        if not value.get("index"):
            raise MarketError("invalid_input", t("members needs the index instrument"))
        index = research.market.instrument_record(value["index"])
        begin, stop = (at, at + 1) if at is not None else (start, end)
        doc = await _load_doc(research, index, kind, fill, environment, coverage, begin, stop)
        if doc is not None:
            note = (
                research.market.registry.entry(doc["source"]).source.note(doc["source"], "members")
                if doc["source"] in research.market.registry.entries
                else None
            )
            weights = research.stored(index["instrumentId"], "weights")
            if fill and research.source_for(index, "weights"):
                weights = await _load_doc(research, index, "weights", fill, environment, coverage, begin, stop)
            first, last = begin or 0, stop or now_ns()
            members = doc["rows"]
            if weights:
                members = weighted_members(members, weights["rows"], as_of)
            for row in members:
                known = int(row.get("knownAt") or row["from"])
                if as_of is not None and known > as_of:
                    continue
                window = research.member_window(row, first, last)
                if window is None:
                    continue
                instrument_id = research.market.identity.find_code_between(index["venueId"], row["code"], *window)
                unmapped += instrument_id is None
                rows.append({
                    "indexId": index["instrumentId"],
                    "instrumentId": instrument_id,
                    "code": row["code"],
                    "from": str(int(row["from"])),
                    "until": str(int(row["until"])) if row["until"] else None,
                    "knownAt": str(known),
                    "weight": row.get("weight"),
                })
    elif value.get("market") and not value.get("instruments"):
        rows, unmapped = await _market_rows(research, value["market"], kind, at, as_of, fill, coverage)
    else:
        instruments = [research.market.instrument_record(item) for item in value.get("instruments") or []]
        if not instruments:
            raise MarketError("invalid_input", t("{kind} needs instruments", kind=kind))
        if kind in MULTI_SOURCE_KINDS and fill:
            est_sec, missing_cnt = await in_worker(
                research.estimate_research_fill,
                instruments,
                kind,
                start,
                end,
                environment,
                pit_mode=pit_mode,
                source=explicit_source,
            )
            if est_sec > FINANCIALS_AWAIT_LIMIT_SECONDS:
                msg = (
                    t(
                        "Fetching financials for {missing} instruments would take about {seconds} s (limit 60 s); run market.fetch first",
                        missing=missing_cnt,
                        seconds=round(est_sec, 1),
                    )
                    if kind == "financials"
                    else t(
                        "Fetching shares for {missing} instruments would take about {seconds} s (limit 60 s); run market.fetch first",
                        missing=missing_cnt,
                        seconds=round(est_sec, 1),
                    )
                )
                raise MarketError(
                    "fill_too_large",
                    msg,
                    details={
                        "estimatedSeconds": round(est_sec, 1),
                        "missingInstruments": missing_cnt,
                        "limitSeconds": FINANCIALS_AWAIT_LIMIT_SECONDS,
                    },
                )
        for instrument in instruments:
            window = value.get("instrumentWindows", {}).get(instrument["instrumentId"], {})
            rows.extend(
                await _load_rows(
                    research,
                    instrument,
                    kind,
                    value,
                    fill,
                    environment,
                    coverage,
                    window.get("asOf", as_of),
                    window.get("start", start),
                    window.get("end", end),
                    window.get("at", at),
                    pit_mode=pit_mode,
                    source=explicit_source,
                    include_prior=include_prior,
                )
            )
    if note is None:
        for item in coverage:
            source_id = (item.get("source") or {}).get("sourceId")
            if source_id in research.market.registry.entries:
                note = research.market.registry.entry(source_id).source.note(source_id, kind)
                if note:
                    break
    if value.get("_allRows"):
        return {
            "kind": kind,
            "rows": rows,
            "total": len(rows),
            "coverage": coverage,
            "unmapped": unmapped,
            "note": note,
            "nextCursor": None,
        }
    page = rows[offset : offset + limit]
    columns = {name: [row.get(name) for row in page] for name in COLUMNS[kind]}
    return {
        "kind": kind,
        "columns": columns,
        "total": len(rows),
        "coverage": coverage,
        "unmapped": unmapped,
        "note": note,
        "nextCursor": str(offset + limit) if offset + limit < len(rows) else None,
    }


async def describe_research(research, value: dict) -> dict:
    instruments = [research.market.instrument_record(item) for item in value.get("instruments") or []]
    kinds = value.get("kinds") or list(KINDS)
    out = []
    for kind in kinds:
        sources: dict[str | None, list[int]] = {}
        count = 0
        for instrument in instruments:
            if kind in ("actions", "factors"):
                doc = research.market.actions.read(instrument["instrumentId"])
                times = [int(r["exDate"]) for r in doc["rows"]]
                source = doc["source"]
            else:
                doc = research.stored(instrument["instrumentId"], kind) if kind in STORED else None
                times = []
                source = doc["source"] if doc else research.source_for(instrument, kind)
                if doc:
                    times = [int(r.get("knownAt") or 0) for r in doc["rows"]]
            if times:
                count += 1
            sources.setdefault(source, []).extend(times)
        source = next((s for s in sources if s), None)
        times = sources.get(source, [])
        out.append({
            "kind": kind,
            "source": research.market.source_ref(source) if source else None,
            "instruments": count,
            "start": str(min(times)) if times else None,
            "end": str(max(times)) if times else None,
        })
    indices = []
    for source_id, entry in research.market.registry.entries.items():
        if not research.market.registry.usable(entry):
            continue
        for index in getattr(entry.source, "indices", lambda _sid: [])(source_id):
            if research.source_for(index["index"], "members") != source_id:
                continue
            indices.append({**index, "source": research.market.source_ref(source_id)})
    return {"kinds": out, "indices": indices}
