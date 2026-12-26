"""Resumable part-based research fetching state machine.

Fixes:
- Propagates ``refresh=True`` so explicit refreshes re-fetch requested parts instead of skipping ``done``.
- Never marks empty part answers (e.g. unfiled quarters) as permanently ``done``.
- Runs ``validate_research_rows`` on every part answer.
- Batches disk commits (every ``PARTS_COMMIT_BATCH`` parts + final commit + error/cancellation flush)
  to eliminate O(N^2) write amplification while preserving full resumption on interruption.
- Preserves existing raw sidecar rows across incremental non-``replace_rows`` financials parts.
"""

from __future__ import annotations

from typing import Any

from ..common import DAY_NS, now_ns
from ..financials_norm import ResearchPayload
from ..sources.extension import ExtensionSource
from .history import dumps, member_periods
from .storage import (
    MULTI_SOURCE_KINDS,
    doc_key,
    filing_mode_from_flags,
    raw_rows_digest,
    split_financials_rows,
    validate_research_rows,
)

PARTS_COMMIT_BATCH = 8


async def fetch_parts(
    research: Any,
    instrument_id: str,
    kind: str,
    source: str,
    target: Any,
    parts: list[str],
    doc: dict | None,
    instrument: dict | None = None,
    *,
    refresh: bool = False,
    progress=None,
) -> dict:
    cov_row = research.market.registry.row(source, instrument, kind) if instrument else {}
    is_pit = bool((cov_row or {}).get("pointInTime", False))
    is_stat = bool((cov_row or {}).get("statutoryLag", False))
    filing_mode = filing_mode_from_flags(is_pit, is_stat)
    source_obj = research.market.registry.entry(source).source
    strict_cols = isinstance(source_obj, ExtensionSource)

    if doc is None or doc.get("source") != source:
        doc = {"source": source, "fetchedAt": now_ns(), "rows": [], "revision": 0, "parts": []}
        if kind in MULTI_SOURCE_KINDS:
            doc["pointInTime"] = is_pit
            doc["statutoryLag"] = is_stat
            doc["filingDateMode"] = filing_mode

    done = set(doc.get("parts") or [])
    empty_checked: dict[str, int] = {}
    for k_part, raw_ts in (doc.get("emptyCheckedAt") or {}).items():
        try:
            empty_checked[str(k_part)] = int(raw_ts)
        except (ValueError, TypeError):
            continue
    storage_id = doc_key(instrument_id, source) if (kind in MULTI_SOURCE_KINDS and source) else instrument_id

    # For incremental financials parts that do NOT replace_rows, keep raw sidecar rows in sync.
    accumulated_raw: list[dict[str, Any]] | None = None
    if kind == "financials":
        existing_raw_doc = research.financials_raw.read_uncached(storage_id)
        accumulated_raw = list((existing_raw_doc or {}).get("rows") or ())

    pending_since_commit = 0
    dirty = False
    batch_size = PARTS_COMMIT_BATCH if kind == "financials" else 2
    inflight_key = (instrument_id, kind, source)

    async def _flush_commit() -> None:
        nonlocal pending_since_commit, dirty, doc
        if not dirty:
            return
        to_commit = doc
        if kind == "financials" and accumulated_raw:
            to_commit = {**doc, "rows": [*doc["rows"], *accumulated_raw]}
        await research._commit(instrument_id, kind, to_commit, source_id=source)
        # Re-normalize in-memory doc to slim standard-only representation for callers.
        if kind == "financials":
            std_rows, _raw = split_financials_rows(to_commit["rows"])
            r_hash = raw_rows_digest(accumulated_raw or [])
            doc = {
                **doc,
                "rows": std_rows,
                **({"rawHash": r_hash, "rawRowCount": len(accumulated_raw or [])} if r_hash else {}),
            }
        pending_since_commit = 0
        dirty = False

    try:
        for part in parts:
            if not refresh:
                if part in done:
                    continue
                checked_at = empty_checked.get(part)
                if checked_at is not None and (now_ns() - checked_at) < DAY_NS:
                    continue
            if progress:
                progress(source, part)
            raw_part = await research.market.registry.call(source, "research_part", target, kind, part)
            extra_meta: dict[str, Any] = {}
            replace_rows = False
            if isinstance(raw_part, ResearchPayload):
                part_rows_raw = raw_part.rows
                extra_meta = dict(raw_part.meta)
                replace_rows = bool(raw_part.replace_rows)
            else:
                part_rows_raw = raw_part

            rows = validate_research_rows(
                kind,
                part_rows_raw,
                source_id=source,
                strict_columns=strict_cols,
            )

            # Empty part responses (e.g. quarter ended but report not filed yet) must NOT be
            # permanently marked done; record a 24h cooldown timestamp so autoFill/estimation skip
            # them within DAY_NS while refresh=True or post-cooldown retries pick up new filings.
            if not rows:
                checked_now = now_ns()
                empty_checked[part] = checked_now
                doc = {
                    **doc,
                    **(extra_meta if (replace_rows and extra_meta) else {}),
                    "emptyCheckedAt": dict(empty_checked),
                    "fetchedAt": checked_now,
                }
                dirty = True
                pending_since_commit += 1
                research._inflight_docs[inflight_key] = doc
                if pending_since_commit >= batch_size:
                    await _flush_commit()
                continue

            empty_checked.pop(part, None)
            if kind == "financials":
                part_std, part_raw = split_financials_rows(rows)
                if replace_rows:
                    combined_std = list(part_std)
                    accumulated_raw = list(part_raw)
                else:
                    seen_std = {dumps(r) for r in doc["rows"]}
                    combined_std = sorted(
                        [*doc["rows"], *(r for r in part_std if dumps(r) not in seen_std)],
                        key=lambda r: (r.get("periodEnd") or "", dumps(r)),
                    )
                    base_raw = accumulated_raw or []
                    seen_raw = {dumps(r) for r in base_raw}
                    accumulated_raw = sorted(
                        [*base_raw, *(r for r in part_raw if dumps(r) not in seen_raw)],
                        key=lambda r: (r.get("periodEnd") or "", dumps(r)),
                    )
                prev_raw_hash = doc.get("rawHash")
                next_raw_hash = raw_rows_digest(accumulated_raw or [])
                changed = (combined_std != doc["rows"]) or (next_raw_hash != prev_raw_hash)
                done.add(part)
                doc = {
                    **doc,
                    **extra_meta,
                    "rows": combined_std,
                    "parts": sorted(done),
                    "fetchedAt": now_ns(),
                    "revision": doc["revision"] + int(changed),
                }
                if empty_checked:
                    doc["emptyCheckedAt"] = dict(empty_checked)
                else:
                    doc.pop("emptyCheckedAt", None)
                if next_raw_hash is not None:
                    doc["rawHash"] = next_raw_hash
                    doc["rawRowCount"] = len(accumulated_raw or [])
                else:
                    doc.pop("rawHash", None)
                    doc.pop("rawRowCount", None)
            else:
                if replace_rows:
                    combined = list(rows)
                elif kind in ("members", "weights"):
                    combined = member_periods([*doc["rows"], *rows])
                else:
                    seen = {dumps(row) for row in doc["rows"]}
                    combined = sorted(
                        [*doc["rows"], *(row for row in rows if dumps(row) not in seen)],
                        key=lambda row: (row.get("date") or row.get("periodEnd") or "", dumps(row)),
                    )
                done.add(part)
                doc = {
                    **doc,
                    **extra_meta,
                    "rows": combined,
                    "parts": sorted(done),
                    "fetchedAt": now_ns(),
                    "revision": doc["revision"] + (combined != doc["rows"]),
                }
                if empty_checked:
                    doc["emptyCheckedAt"] = dict(empty_checked)
                else:
                    doc.pop("emptyCheckedAt", None)

            dirty = True
            pending_since_commit += 1
            research._inflight_docs[inflight_key] = doc
            if pending_since_commit >= batch_size:
                await _flush_commit()
    except BaseException:
        # Flush already-completed parts so interrupted/cancelled fetches resume without losing work.
        if dirty:
            await _flush_commit()
        raise
    finally:
        research._inflight_docs.pop(inflight_key, None)

    await _flush_commit()
    return doc
