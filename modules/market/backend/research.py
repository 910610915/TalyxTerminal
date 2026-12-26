"""Research data: corporate actions and factors, index member history, classification, shares, financials.

Rows are stored per ``(instrument, kind)`` (or per ``(instrument, source)`` for multi-source kinds
``financials`` and ``shares`` so e.g. BaoStock strict PIT and Eastmoney statutory-lag coexist with
zero overwrites) and read with their ``knownAt``: ``asOf`` keeps only what was knowable by then.
Canonical ``financials`` documents store ONLY the 29 standard metrics (+ lightweight ``epsQuarterBase``)
in ``research/financials/<key>.json`` under a small LRU cache bound, while low-frequency ``raw:*``
rows live in ``research/financials_raw/<key>.json`` with zero in-memory caching and are streamed
from disk only when ``scope in ("raw", "all")``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from talyx_sdk.i18n import t

from .common import DAY_NS, MarketError, now_ns, ns_of_date
from .financials_norm import ResearchPayload
from .research_parts.estimation import estimate_item as _estimate_item
from .research_parts.estimation import estimate_research_fill as _estimate_research_fill
from .research_parts.history import (
    _day,
    _text,
    classification_history,
    code_at,
    dumps,
    member_periods,
    merged_classification,
    snapshot_days,
    weighted_members,
)
from .research_parts.parts_sync import fetch_parts as _fetch_parts
from .research_parts.reader import (
    classification_days as _classification_days,
)
from .research_parts.reader import (
    describe_research as _describe_research,
)
from .research_parts.reader import (
    market_doc as _market_doc,
)
from .research_parts.reader import (
    market_sources as _market_sources,
)
from .research_parts.reader import (
    read_research as _read_research,
)
from .research_parts.storage import (
    BULK_DOC_MAX_CACHED,
    COLUMNS,
    DEFAULT_FINANCIALS_SEC_PER_INSTRUMENT,
    FINANCIALS_AWAIT_LIMIT_SECONDS,
    KINDS,
    MULTI_SOURCE_KINDS,
    STORED,
    build_venue_source_ranks,
    doc_filing_date_mode,
    doc_key,
    doc_matches_pit_mode,
    effective_pit_mode,
    filing_mode_from_flags,
    parse_doc_key,
    prepare_financials_write,
    raw_rows_digest,
    row_scope_of,
    split_financials_rows,
    stored_source_rank_key,
    validate_research_rows,
)
from .routing import in_worker
from .sources.extension import ExtensionSource
from .store import DocumentStore

# Preserve private helper aliases imported by sibling modules / tests.
_doc_filing_date_mode = doc_filing_date_mode
_doc_matches_pit_mode = doc_matches_pit_mode

__all__ = [
    "BULK_DOC_MAX_CACHED",
    "COLUMNS",
    "DEFAULT_FINANCIALS_SEC_PER_INSTRUMENT",
    "FINANCIALS_AWAIT_LIMIT_SECONDS",
    "KINDS",
    "MULTI_SOURCE_KINDS",
    "STORED",
    "Research",
    "_day",
    "_doc_filing_date_mode",
    "_doc_matches_pit_mode",
    "_text",
    "classification_history",
    "code_at",
    "doc_key",
    "dumps",
    "member_periods",
    "merged_classification",
    "parse_doc_key",
    "snapshot_days",
    "validate_research_rows",
    "weighted_members",
]


class Research:
    def __init__(self, market):
        self.market = market
        self.documents = {
            kind: DocumentStore(
                market.root / "research",
                kind,
                max_cached=BULK_DOC_MAX_CACHED if kind in MULTI_SOURCE_KINDS else None,
            )
            for kind in (*STORED, "weights")
        }
        # Raw source-native financial facts never stay resident in RAM.
        self.financials_raw = DocumentStore(market.root / "research", "financials_raw", max_cached=0)
        self.on_financials_commit: Callable[[str], None] | None = None
        self.on_shares_commit: Callable[[str], None] | None = None
        self._locks: dict[tuple[str, str, str], asyncio.Lock] = {}
        self._index_cache: dict[str, tuple[int, dict[str, list[str]]]] = {}
        self._inflight_docs: dict[tuple[str, str, str], dict] = {}

    # ── sources and multi-source storage ────────────────────────────────────

    def _doc_ids_for(self, instrument_id: str, kind: str) -> list[str]:
        store = self.documents[kind]
        if kind not in MULTI_SOURCE_KINDS:
            return [instrument_id]
        cached = self._index_cache.get(kind)
        if cached is None or cached[0] != store.version:
            mapping: dict[str, list[str]] = {}
            for raw_id in store.ids():
                inst_id, _src = parse_doc_key(raw_id)
                mapping.setdefault(inst_id, []).append(raw_id)
            self._index_cache[kind] = (store.version, mapping)
            cached = self._index_cache[kind]
        return list(cached[1].get(instrument_id) or ())

    def stored_docs(self, instrument_id: str, kind: str) -> list[tuple[str | None, dict]]:
        """All stored ``(sourceId, doc)`` pairs for ``instrument_id`` under ``kind``."""
        store = self.documents[kind]
        if kind not in MULTI_SOURCE_KINDS:
            doc = store.read(instrument_id)
            return [(doc.get("source"), doc)] if doc is not None else []
        out: list[tuple[str | None, dict]] = []
        seen_keys: set[str] = set()
        for raw_key in self._doc_ids_for(instrument_id, kind):
            doc = store.read(raw_key)
            if doc is None:
                continue
            _iid, key_src = parse_doc_key(raw_key)
            src = doc.get("source") or key_src
            out.append((src, doc))
            seen_keys.add(raw_key)
        # Fallback check for an unindexed legacy single-key write.
        if instrument_id not in seen_keys:
            legacy = store.read(instrument_id)
            if legacy is not None:
                out.append((legacy.get("source"), legacy))
        return out

    def read_raw_rows(
        self,
        instrument_id: str,
        doc: dict[str, Any],
        *,
        source_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Stream ``scope == 'raw'`` rows from ``financials_raw`` uncached (plus any legacy inline raw rows)."""
        src = source_id or doc.get("source")
        inline_raw = [dict(r) for r in (doc.get("rows") or ()) if row_scope_of(r) == "raw"]
        storage_keys: list[str] = []
        if src:
            storage_keys.append(doc_key(instrument_id, str(src)))
        storage_keys.append(instrument_id)
        for key in storage_keys:
            raw_doc = self.financials_raw.read_uncached(key)
            if raw_doc and raw_doc.get("rows"):
                sidecar_rows = [dict(r) for r in raw_doc["rows"]]
                if inline_raw:
                    seen = {dumps(r) for r in sidecar_rows}
                    sidecar_rows.extend(r for r in inline_raw if dumps(r) not in seen)
                return sidecar_rows
        return inline_raw

    def _check_source_pit_compatibility(
        self,
        source: str,
        instrument: dict,
        kind: str,
        cov_row: dict[str, Any],
        pit_mode: str | None,
    ) -> None:
        is_pit = bool(cov_row.get("pointInTime"))
        is_stat = bool(cov_row.get("statutoryLag"))
        if kind == "financials":
            if pit_mode == "strict" and not is_pit:
                raise MarketError(
                    "unsupported",
                    t("Source {source} does not provide strict point-in-time financials", source=source),
                    source_id=source,
                )
            if pit_mode in ("statutory_lag", None) and not (is_pit or is_stat):
                raise MarketError(
                    "unsupported",
                    t("Source {source} does not provide point-in-time or statutory-lag financials", source=source),
                    source_id=source,
                )
        elif kind == "shares":
            if pit_mode == "strict" and not is_pit:
                raise MarketError(
                    "unsupported",
                    t("Source {source} does not provide strict point-in-time shares", source=source),
                    source_id=source,
                )
            if pit_mode == "statutory_lag" and not (is_pit or is_stat):
                raise MarketError(
                    "unsupported",
                    t("Source {source} does not provide point-in-time or statutory-lag shares", source=source),
                    source_id=source,
                )

    def source_for(
        self,
        instrument: dict,
        kind: str,
        *,
        pit_mode: str | None = None,
        source: str | None = None,
    ) -> str | None:
        eff_pit = effective_pit_mode(kind, pit_mode, explicit_source=source)
        if source is not None:
            entry = self.market.registry.entry(source)
            if not self.market.registry.usable(entry):
                raise MarketError(
                    "unsupported",
                    t("Data source {source} is not configured or enabled", source=source),
                    source_id=source,
                )
            cov_row = self.market.registry.row(source, instrument, kind)
            if cov_row is None:
                raise MarketError(
                    "unsupported",
                    t("{source} does not provide {kind} for {symbol}", source=source, kind=kind, symbol=instrument["symbol"]),
                    source_id=source,
                )
            self._check_source_pit_compatibility(source, instrument, kind, cov_row, eff_pit)
            return source
        ranked = self.market.registry.rank(
            instrument,
            kind,
            history=False,
            pit_mode=eff_pit if kind in MULTI_SOURCE_KINDS else None,
        )
        return ranked[0][0] if ranked else None

    def stored(
        self,
        instrument_id: str,
        kind: str,
        *,
        source: str | None = None,
        pit_mode: str | None = None,
    ) -> dict | None:
        store = self.documents[kind]
        if kind not in MULTI_SOURCE_KINDS:
            return store.read(instrument_id)
        registry = self.market.registry
        if source is not None:
            inflight = self._inflight_docs.get((instrument_id, kind, source))
            if inflight is not None:
                return inflight if doc_matches_pit_mode(kind, inflight, pit_mode, registry=registry) else None
            composite = store.read(doc_key(instrument_id, source))
            if composite is not None:
                return composite if doc_matches_pit_mode(kind, composite, pit_mode, registry=registry) else None
            legacy = store.read(instrument_id)
            if legacy is not None and (legacy.get("source") in (source, None)):
                return legacy if doc_matches_pit_mode(kind, legacy, pit_mode, registry=registry) else None
            return None

        docs = [
            (src, doc)
            for src, doc in self.stored_docs(instrument_id, kind)
            if doc_matches_pit_mode(kind, doc, pit_mode, registry=registry)
        ]
        if not docs:
            return None
        if kind == "shares":
            non_empty_docs = [(src, doc) for src, doc in docs if doc.get("rows")]
            if non_empty_docs:
                docs = non_empty_docs
        if len(docs) == 1:
            return docs[0][1]

        rec = self.market.identity.record(instrument_id)
        venue = str((rec or {}).get("venueId") or "")
        rank_map = (
            build_venue_source_ranks(
                self.market,
                {venue},
                kind,
                pit_mode if (kind != "financials" or pit_mode is not None) else "strict",
            )
            if venue
            else {}
        )
        _best_src, best_doc = min(
            docs,
            key=lambda item: stored_source_rank_key(
                self.market,
                venue,
                item[0],
                kind,
                pit_mode,
                rank_map=rank_map,
                doc=item[1],
            ),
        )
        return best_doc

    def _write_financials_files(self, storage_id: str, document: dict, *, source_id: str | None = None) -> dict:
        main_doc, raw_doc = prepare_financials_write(document, source_id=source_id)
        self.documents["financials"].write(storage_id, main_doc)
        if raw_doc is not None:
            self.financials_raw.write(storage_id, raw_doc)
        else:
            self.financials_raw.delete(storage_id)
        return main_doc

    def write_financials(self, instrument_id: str, document: dict, *, source: str | None = None) -> None:
        """Synchronously write a financials document (standard + raw sidecar) and notify ``on_financials_commit``."""
        src = source or document.get("source")
        storage_id = doc_key(instrument_id, src) if src else instrument_id
        self._write_financials_files(storage_id, document, source_id=src)
        if self.on_financials_commit is not None:
            self.on_financials_commit(instrument_id)

    def write_shares(self, instrument_id: str, document: dict, *, source: str | None = None) -> None:
        """Synchronously write a shares document under ``(instrumentId, sourceId)`` and notify ``on_shares_commit``."""
        src = source or document.get("source")
        payload = {**document, "source": src} if src else dict(document)
        payload.setdefault("revision", 1)
        payload.setdefault("fetchedAt", now_ns())
        storage_id = doc_key(instrument_id, src) if src else instrument_id
        self.documents["shares"].write(storage_id, payload)
        if self.on_shares_commit is not None:
            self.on_shares_commit(instrument_id)

    async def _commit(
        self,
        instrument_id: str,
        kind: str,
        document: dict,
        *,
        source_id: str | None = None,
    ) -> None:
        """Keep this instrument's fetch lock until its accepted answer is on disk, even when the job is stopped."""
        src = source_id or document.get("source")
        storage_id = doc_key(instrument_id, src) if (kind in MULTI_SOURCE_KINDS and src) else instrument_id
        if kind == "financials":
            writing = asyncio.create_task(
                in_worker(self._write_financials_files, storage_id, document, source_id=src)
            )
        else:
            writing = asyncio.create_task(in_worker(self.documents[kind].write, storage_id, document))
        cancelled = False
        while not writing.done():
            try:
                await asyncio.shield(writing)
            except asyncio.CancelledError:
                cancelled = True
        writing.result()
        if kind == "financials" and self.on_financials_commit is not None:
            self.on_financials_commit(instrument_id)
        elif kind == "shares" and self.on_shares_commit is not None:
            self.on_shares_commit(instrument_id)
        if cancelled:
            raise asyncio.CancelledError

    async def ensure(
        self,
        instrument: dict,
        kind: str,
        environment: str = "production",
        *,
        refresh: bool = False,
        start: int | None = None,
        end: int | None = None,
        progress=None,
        pit_mode: str | None = None,
        source: str | None = None,
    ) -> dict | None:
        """The stored document, fetched once from the ranked (or explicit) source when there is none."""
        instrument_id = instrument["instrumentId"]
        eff_pit = effective_pit_mode(kind, pit_mode, explicit_source=source)
        resolved_source = self.source_for(instrument, kind, pit_mode=eff_pit, source=source)
        if progress and resolved_source:
            progress(resolved_source, None)
        lock = self._locks.setdefault((instrument_id, kind, resolved_source or ""), asyncio.Lock())
        async with lock:
            doc = self.stored(
                instrument_id,
                kind,
                source=resolved_source,
                pit_mode=eff_pit if resolved_source is None else None,
            )
            target = self.market.data.target(instrument, environment, resolved_source) if resolved_source else None
            parts_of = (
                getattr(self.market.registry.entry(resolved_source).source, "research_parts", None)
                if resolved_source
                else None
            )
            parts = parts_of(resolved_source, target, kind, start, end) if parts_of else None
            if parts is not None:
                assert resolved_source is not None
                return await _fetch_parts(
                    self,
                    instrument_id,
                    kind,
                    resolved_source,
                    target,
                    parts,
                    doc,
                    instrument,
                    refresh=refresh, progress=progress,
                )
            cooldown_due = (
                kind in MULTI_SOURCE_KINDS
                and doc is not None
                and int(doc.get("fetchedAt") or 0) < (end if end is not None else now_ns())
                and (now_ns() - int(doc.get("fetchedAt") or 0)) >= DAY_NS
            )
            if doc is not None and not refresh and not cooldown_due:
                return doc
            if resolved_source is None:
                if doc is not None:
                    return doc
                raise MarketError(
                    "unsupported",
                    t("No configured source gives {kind} for {symbol}", kind=kind, symbol=instrument["symbol"]),
                )
            raw_answer = await self.market.registry.call(resolved_source, "research", target, kind)
            if isinstance(raw_answer, ResearchPayload):
                raw_rows = raw_answer.rows
                extra_meta = dict(raw_answer.meta)
            else:
                raw_rows = raw_answer
                extra_meta = {}
            source_obj = self.market.registry.entry(resolved_source).source
            rows = validate_research_rows(
                kind,
                raw_rows,
                source_id=resolved_source,
                strict_columns=isinstance(source_obj, ExtensionSource),
            )
            if kind == "classification" and doc is not None and doc["source"] == resolved_source:
                rows = merged_classification(doc["rows"], rows)
            if kind == "financials":
                std_rows, sidecar_raw = split_financials_rows(rows)
                new_raw_hash = raw_rows_digest(sidecar_raw)
                same = (
                    doc is not None
                    and doc.get("source") == resolved_source
                    and doc.get("rows") == std_rows
                    and doc.get("rawHash") == new_raw_hash
                    and doc.get("epsQuarterBase") == extra_meta.get("epsQuarterBase")
                )
            else:
                same = doc is not None and doc["source"] == resolved_source and doc["rows"] == rows
            cov_row = self.market.registry.row(resolved_source, instrument, kind) or {}
            is_pit = bool(extra_meta.get("pointInTime", cov_row.get("pointInTime", False)))
            is_stat = bool(extra_meta.get("statutoryLag", cov_row.get("statutoryLag", False)))
            filing_mode = extra_meta.get("filingDateMode") or filing_mode_from_flags(is_pit, is_stat)
            new_doc: dict[str, Any] = {
                **extra_meta,
                "source": resolved_source,
                "fetchedAt": now_ns(),
                "rows": rows,
                "revision": doc["revision"] if same else (doc["revision"] + 1) if doc else 1,
            }
            if kind in MULTI_SOURCE_KINDS:
                new_doc.setdefault("pointInTime", is_pit)
                new_doc.setdefault("statutoryLag", is_stat)
                new_doc.setdefault("filingDateMode", filing_mode)
            await self._commit(instrument_id, kind, new_doc, source_id=resolved_source)
            if kind == "financials":
                return self.stored(instrument_id, kind, source=resolved_source) or new_doc
            return new_doc

    async def fetch(
        self,
        instrument: dict,
        kind: dict,
        start,
        end,
        environment,
        *,
        progress=None,
        pit_mode: str | None = None,
        source: str | None = None,
        force_refresh: bool = False,
    ) -> int:
        """A fetch job item of a research kind; returns the rows now stored."""
        name = kind["kind"]
        if name in ("actions", "factors"):
            if instrument["identityVersion"] != 2:
                return 0
            from vocabulary.instruments import MarketInstrument, ohlcv_series

            series = ohlcv_series(
                MarketInstrument.from_wire(instrument),
                "1d",
                adjustment="split_dividend" if name == "factors" else "raw",
            )
            plan = await in_worker(self.market.data.plan, instrument, series, start, environment=environment)
            await self.market.data.fill_actions(
                plan, start or ns_of_date("1970-01-02"), end or now_ns(), None, environment
            )
            return len((await in_worker(self.market.actions.read, instrument["instrumentId"]))["rows"])
        if name not in STORED:
            raise MarketError("invalid_input", t("{name} is not a research kind", name=name))
        if name == "classification" and _market_sources(self, instrument["venueId"], name):
            days = _classification_days(instrument, start, end)
            for day in days:
                if progress:
                    progress(_market_sources(self, instrument["venueId"], name)[0], _day(day))
                await _market_doc(self, instrument["venueId"], name, day)
            return len(days)
        eff_pit = effective_pit_mode(name, pit_mode, explicit_source=source)
        resolved_source = self.source_for(instrument, name, pit_mode=eff_pit, source=source)
        stored = await in_worker(
            self.stored,
            instrument["instrumentId"],
            name,
            source=resolved_source,
            pit_mode=eff_pit if resolved_source is None else None,
        )
        parts_of = (
            getattr(self.market.registry.entry(resolved_source).source, "research_parts", None)
            if resolved_source
            else None
        )
        is_part_source = False
        if parts_of is not None and resolved_source is not None:
            target = self.market.data.target(instrument, environment, resolved_source)
            is_part_source = parts_of(resolved_source, target, name, start, end) is not None
        # Part-based sources resume unfinished parts cleanly without re-fetching completed quarters;
        # empty unfiled quarters carry a 24h cooldown unless force_refresh=True.
        # Non-part sources align with estimation.py / ensure(): skip re-fetch inside 24h cooldown
        # so interrupted/resumed jobs never re-download already-fetched instruments from scratch.
        if force_refresh:
            refresh = True
        elif is_part_source:
            refresh = False
        elif stored is None:
            refresh = True
        else:
            now = now_ns()
            fetched_at = int(stored.get("fetchedAt") or 0)
            target_end = end if end is not None else now
            refresh = (now - fetched_at) >= DAY_NS and fetched_at < target_end
        doc = await self.ensure(
            instrument,
            name,
            environment,
            refresh=refresh, progress=progress,
            start=start,
            end=end,
            pit_mode=eff_pit,
            source=source,
        )
        if name == "members" and self.source_for(instrument, "weights"):
            await self.ensure(instrument, "weights", environment, start=start, end=end)
        if not doc:
            return 0
        return len(doc["rows"]) + int(doc.get("rawRowCount") or 0)

    # ── estimation helpers (delegated to research_parts/estimation.py) ──────

    def estimate_item(
        self,
        instrument: dict,
        kind: str,
        start: int | None,
        end: int | None,
        environment: str = "production",
        *,
        pit_mode: str | None = None,
        source: str | None = None,
    ) -> dict[str, Any] | None:
        return _estimate_item(
            self,
            instrument,
            kind,
            start,
            end,
            environment,
            pit_mode=pit_mode,
            source=source,
        )

    def estimate_research_fill(
        self,
        instruments: list[dict],
        kind: str,
        start: int | None,
        end: int | None,
        environment: str = "production",
        *,
        pit_mode: str | None = None,
        source: str | None = None,
    ) -> tuple[float, int]:
        return _estimate_research_fill(
            self,
            instruments,
            kind,
            start,
            end,
            environment,
            pit_mode=pit_mode,
            source=source,
        )

    def estimate_financials_fill(
        self,
        instruments: list[dict],
        start: int | None,
        end: int | None,
        environment: str = "production",
        *,
        pit_mode: str = "strict",
        source: str | None = None,
    ) -> tuple[float, int]:
        return _estimate_research_fill(
            self,
            instruments,
            "financials",
            start,
            end,
            environment,
            pit_mode=pit_mode,
            source=source,
        )

    # ── members ─────────────────────────────────────────────────────────────

    async def index_record(self, index) -> dict:
        if isinstance(index, dict):
            return self.market.instrument_record(index)
        return (await self.market.instruments.resolve({"text": index}))["instrument"]

    @staticmethod
    def member_window(row: dict, start: int, end: int) -> tuple[int, int] | None:
        """The part of a member row inside [start, end), or None when they don't overlap."""
        row_until = int(row["until"]) if row["until"] else end
        first, last = max(int(row["from"]), start), min(row_until, end)
        return (first, last) if first < last else None

    async def members_between(
        self,
        index,
        start: int | None,
        end: int | None,
        *,
        candidates: bool = False,
        allow_fetch: bool = True,
    ) -> tuple[list[dict], int]:
        """Instruments that were members at any time in [start, end), and how many members map to none."""
        record = await self.index_record(index)
        if allow_fetch:
            doc = await self.ensure(record, "members", start=start, end=end)
        else:
            doc = self.stored(record["instrumentId"], "members")
            if doc is None:
                return [], 0
        start = start if start is not None else 0
        end = end if end is not None else now_ns()
        found: dict[str, dict] = {}
        unmapped = 0
        for row in doc["rows"]:
            window = self.member_window(row, start, end)
            if window is None:
                continue
            instrument_id = self.market.identity.find_code_between(record["venueId"], row["code"], *window)
            if instrument_id is None and candidates:
                holder = self.market.identity.find_code(record["venueId"], row["code"])
                holder_record = self.market.identity.record(holder) if holder else None
                if holder_record and holder_record.get("listedFrom") is None:
                    instrument_id = holder
            if instrument_id is None:
                unmapped += 1
                continue
            found.setdefault(instrument_id, self.market.identity.record(instrument_id))
        return [value for value in found.values() if value], unmapped

    # ── reading and describe (delegated to research_parts/reader.py) ────────

    async def read(self, value: dict) -> dict:
        return await _read_research(self, value)

    async def describe(self, value: dict) -> dict:
        return await _describe_research(self, value)
