"""``write_data``: import price/tick files as their own datasets, and delete local data.

An import reads CSV, TSV, TXT, or Parquet files (single file or folder), one instrument per
file or a code column. Preview (``scan_folder`` / ``scan``) inspects only a small head sample
(<= 256 KB for text, metadata + first batch for Parquet) so even 500 MB files preview in
milliseconds. Actual import streams fixed-size chunks directly into ``SeriesStore``
``ReplaceTransaction`` partitions with bounded memory.

What the caller does not say is detected per file: delimiter (comma, tab, semicolon, whitespace),
header vs headerless, format preset (MT5 bars/ticks, generic OHLCV/quotes/trades), kind
(``bars``, ``quotes``, ``trades``), code from a code column or filename, timeframe (including
sub-minute ``1s``-``30s``), and timezone. Imported rows are kept as the instrument's
``import:<id>`` series, beside and never instead of the source's.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
from talyx_sdk.i18n import t

from vocabulary.identity import normalize_timeframe, timeframe_nanoseconds
from vocabulary.instruments import MarketInstrument, default_session_scope

from . import bars, calendars, codes, derived
from .common import DAY_NS, MarketError, now_ns
from .import_parser import (
    CHUNK_ROWS,
    SUPPORTED_EXTENSIONS,
    FastTimeParser,
    FileProbe,
    code_of_name,
    common_gap_timeframe,
    file_name,
    iter_file_chunks,
    parse_preview_chunk,
    probe_file,
    timeframe_of_name,
)
from .routing import in_worker
from .store import DocumentStore, ReplaceTransaction, SeriesKey

MAX_REJECTED = 20
MAX_FILE = 512 * 1024 * 1024
MAX_STREAM_FILE = 4 * 1024 * 1024 * 1024
_AUTO_LISTING_MARKETS = frozenset({"US", "CN", "HK", "TW", "FX"})
_FX_PAIR_CCYS = frozenset({"EUR", "USD", "GBP", "JPY", "CHF", "AUD", "NZD", "CAD", "CNH", "HKD", "SGD", "XAU", "XAG"})


def _is_fx_pair_code(code: str | None) -> bool:
    if not code:
        return False
    up = code.strip().upper()
    return len(up) == 6 and up.isalpha() and up[:3] in _FX_PAIR_CCYS and up[3:] in _FX_PAIR_CCYS and up[:3] != up[3:]


def _infer_bars_timeframe(ctx: dict[str, Any], times_groups: list[np.ndarray], date_only: bool) -> str:
    if ctx["explicit_tf"]:
        return normalize_timeframe(ctx["explicit_tf"])
    has_intervals = any(
        len(arr) >= 2 and bool((np.diff(np.sort(arr)) > 0).any())
        for arr in times_groups
    )
    if has_intervals or date_only:
        return normalize_timeframe(common_gap_timeframe(times_groups, date_only))
    if ctx.get("filename_tf"):
        return normalize_timeframe(ctx["filename_tf"])
    return normalize_timeframe(common_gap_timeframe(times_groups, date_only))


def folder_files(folder: Path) -> list[str]:
    """Return supported files inside ``folder``, or ``[str(folder)]`` when ``folder`` is a single file."""
    if folder.is_file():
        return [str(folder)]
    if not folder.is_dir():
        raise MarketError("not_found", t("No file or folder {folder}", folder=folder))
    return sorted(
        str(path)
        for path in folder.iterdir()
        if path.is_file() and path.suffix.lower() in SUPPORTED_EXTENSIONS
    )


async def read_import_file(path: str) -> bytes:
    def read():
        target = Path(path)
        if target.stat().st_size > MAX_FILE:
            raise MarketError("invalid_file", t("{path} is larger than 512 MB", path=path))
        return target.read_bytes()

    return await in_worker(read)


def _name(path: str) -> str:
    return file_name(path)


@dataclass
class _BarDedupState:
    max_open: int | None = None
    prev_end: int | None = None
    seen_unordered: set[int] | None = None


@dataclass
class _TickSpanState:
    prev_end: int | None = None


def _probe_error_dict(probe: FileProbe, problem: str, rejected: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "file": probe.name,
        "problem": problem,
        "kind": probe.mapping.kind if probe.mapping else None,
        "delimiter": probe.delimiter,
        "hasHeader": probe.has_header,
        "preset": probe.mapping.preset if probe.mapping else None,
        "columns": probe.columns,
        "sampleRows": probe.sample_rows,
        "detectedMapping": probe.mapping.detected_dict(probe.columns) if probe.mapping else {},
        "fileBytes": probe.file_bytes,
    }
    if rejected is not None:
        out["rejected"] = rejected
    return out


def _resolve_context(probe: FileProbe, spec: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    assert probe.mapping is not None
    stem = Path(probe.name).stem
    file_code = spec.get("symbol") or code_of_name(stem, spec.get("fileNameCode"))
    if probe.mapping.code_idx is None and not file_code:
        return None, t("Has no code column and its name gives no code")

    typed_market, _code = codes.parse_typed(file_code or "")
    prefix, sep, symbol = (file_code or "").partition(":")
    contract_venue = prefix if sep and "/" in symbol and "/" not in prefix else None
    inferred_market = "FX" if _is_fx_pair_code(file_code) else None
    venue = spec.get("market") or contract_venue or typed_market or inferred_market or "US"
    if venue.upper() in codes.MARKET_CALENDARS:
        market_name = venue.upper()
    elif venue.lower().startswith("mt5:"):
        market_name = "mt5:" + venue[4:]
    else:
        market_name = venue.lower()
    calendar = codes.MARKET_CALENDARS.get(market_name, market_name if market_name.startswith("mt5:") else "24_7")
    exchange_zone = ZoneInfo(calendars.timezone(calendar))

    tz_spec = spec.get("timezone")
    if tz_spec:
        try:
            zone = ZoneInfo(tz_spec)
        except (KeyError, ValueError):
            return None, t("Unknown time zone {tz}", tz=tz_spec)
    else:
        zone = exchange_zone

    explicit_tf: str | None = None
    filename_tf: str | None = None
    if probe.mapping.kind == "bars":
        raw_tf = spec.get("timeframe")
        if raw_tf:
            try:
                explicit_tf = normalize_timeframe(raw_tf)
            except ValueError:
                return None, t("Invalid timeframe {timeframe}", timeframe=raw_tf)
        name_tf = timeframe_of_name(stem)
        if name_tf:
            try:
                filename_tf = normalize_timeframe(name_tf)
            except ValueError:
                filename_tf = None

    return {
        "stem": stem,
        "file_code": file_code,
        "market": market_name,
        "calendar": calendar,
        "exchange_zone": exchange_zone,
        "zone": zone,
        "explicit_tf": explicit_tf,
        "filename_tf": filename_tf,
    }, None


def _normalize_code_for_market(code: str, market_name: str) -> tuple[str | None, str | None]:
    prefix, sep, symbol = code.partition(":")
    if sep and "/" in symbol and "/" not in prefix:
        if prefix.lower() != market_name.lower():
            return None, t("{code} does not belong to {market}", code=code, market=market_name)
        code = symbol
    if "/" in code and market_name.upper() in codes.MARKET_CALENDARS:
        return None, t("Specify the exchange of the existing contract {code}", code=code)
    return code, None


def _match_holders(
    times: np.ndarray,
    lines: np.ndarray,
    market_name: str,
    code: str,
    holders: list[tuple[int, int | None, str]],
    max_rejected: int,
) -> tuple[dict[str | None, np.ndarray], list[dict[str, Any]], int]:
    """Vectorized matching of row timestamps against identity code_holders."""
    n = len(times)
    if n == 0:
        return {}, [], 0

    reason_text = t("No unique {market} instrument for {code} on this date", market=market_name, code=code)

    if not holders:
        if market_name in _AUTO_LISTING_MARKETS:
            return {None: np.arange(n, dtype=np.int64)}, [], 0
        rejected = [{"line": int(lines[i]), "reason": reason_text} for i in range(min(n, max_rejected))]
        return {}, rejected, n

    if len(holders) == 1:
        lo, hi, inst_id = holders[0]
        mask = (times >= lo) if hi is None else ((times >= lo) & (times < hi))
        if bool(mask.all()):
            return {inst_id: np.arange(n, dtype=np.int64)}, [], 0
        good = np.flatnonzero(mask)
        bad = np.flatnonzero(~mask)
        rejected = [{"line": int(lines[int(i)]), "reason": reason_text} for i in bad[:max_rejected]]
        groups = {inst_id: good} if len(good) else {}
        return groups, rejected, int(len(bad))

    # Multiple historical holders (e.g. reused ticker)
    match_count = np.zeros(n, dtype=np.int32)
    matched_idx = np.full(n, -1, dtype=np.int32)
    for h_i, (lo, hi, _inst_id) in enumerate(holders):
        m = (times >= lo) if hi is None else ((times >= lo) & (times < hi))
        match_count += m
        matched_idx = np.where(m & (match_count == 1), h_i, matched_idx)

    valid = match_count == 1
    groups: dict[str | None, np.ndarray] = {}
    for h_i, (_lo, _hi, inst_id) in enumerate(holders):
        idx = np.flatnonzero(valid & (matched_idx == h_i))
        if len(idx):
            groups[inst_id] = idx
    bad = np.flatnonzero(~valid)
    rejected = [{"line": int(lines[int(i)]), "reason": reason_text} for i in bad[:max_rejected]]
    return groups, rejected, int(len(bad))


def _bar_opens_closes(calendar: str, timeframe: str, times: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    step = timeframe_nanoseconds(timeframe)
    if step is None or step >= DAY_NS:
        opens = calendars.period_starts(calendar, timeframe, times)
        closes = calendars.period_ends(calendar, timeframe, opens)
        return opens, closes
    return times, times + step


def _dedupe_bar_opens(
    opens: np.ndarray,
    lines: np.ndarray,
    state: _BarDedupState,
    max_rejected: int,
    *,
    prior_times_fn=None,
) -> tuple[np.ndarray | None, list[dict[str, Any]], int]:
    """Deduplicate bar open timestamps across streaming chunks with O(1) memory on chronological files."""
    n = len(opens)
    if n == 0:
        return None, [], 0

    # Fast path 1: strictly increasing & strictly after previous chunk -> zero duplicates, O(1) RAM
    if (
        state.seen_unordered is None
        and (state.max_open is None or int(opens[0]) > state.max_open)
        and (n == 1 or bool(np.all(opens[1:] > opens[:-1])))
    ):
        state.max_open = int(opens[-1])
        return None, [], 0

    dup_reason = t("a second row for the same time")

    # Fast path 2: non-decreasing (adjacent duplicates only) -> O(1) RAM
    if (
        state.seen_unordered is None
        and (state.max_open is None or int(opens[0]) >= state.max_open)
        and (n == 1 or bool(np.all(opens[1:] >= opens[:-1])))
    ):
        keep = np.ones(n, dtype=bool)
        if state.max_open is not None and int(opens[0]) == state.max_open:
            keep[0] = False
        if n > 1:
            keep[1:] = opens[1:] != opens[:-1]
        state.max_open = int(opens[-1])
        bad = np.flatnonzero(~keep)
        rejected = [{"line": int(lines[int(i)]), "reason": dup_reason} for i in bad[:max_rejected]]
        return keep, rejected, int(len(bad))

    # General fallback: unsorted timestamps
    if state.seen_unordered is None:
        state.seen_unordered = set()
        if prior_times_fn is not None:
            prior = prior_times_fn()
            if len(prior):
                state.seen_unordered.update(prior.tolist())
        elif state.max_open is not None:
            state.seen_unordered.add(state.max_open)
    seen = state.seen_unordered
    keep_arr = np.ones(n, dtype=bool)
    rejected_list: list[dict[str, Any]] = []
    rejected_total = 0
    for i in range(n):
        val = int(opens[i])
        if val in seen:
            keep_arr[i] = False
            rejected_total += 1
            if len(rejected_list) < max_rejected:
                rejected_list.append({"line": int(lines[i]), "reason": dup_reason})
        else:
            seen.add(val)
    if state.max_open is None or int(opens.max()) > state.max_open:
        state.max_open = int(opens.max())
    return keep_arr, rejected_list, rejected_total


class WriteData:
    def __init__(self, market):
        self.market = market
        self.imports = DocumentStore(market.root, "imports")

    # ── entry ───────────────────────────────────────────────────────────────

    async def run(self, value: dict, *, read, approve=None) -> dict:
        """``read(path) -> bytes`` reads one named file using the caller's workspace for relative paths."""
        operation = value["operation"]
        if approve is not None:
            await approve(operation)
        if operation["op"] == "import":
            return await self.import_files(operation["paths"], operation.get("spec") or {}, read)
        return await self.delete(operation)

    # ── import ──────────────────────────────────────────────────────────────

    async def scan_folder(self, folder: Path, spec: dict) -> dict:
        files = await self.scan(await in_worker(folder_files, folder), spec, read_import_file)
        return {"folder": str(folder), "files": files}

    async def import_folder(self, folder: Path, spec: dict) -> dict:
        paths = await in_worker(folder_files, folder)
        if not paths:
            raise MarketError("invalid_file", t("No supported data files in {folder}", folder=folder))
        default_name = folder.stem if folder.is_file() else folder.name
        return await self.import_files(paths, {"name": default_name, **spec}, read_import_file)

    async def scan(self, paths: list[str], spec: dict, read) -> list[dict]:
        """Fast sampled preview of what an import would do, per file, without writing anything."""
        use_disk_stream = read is None or read is read_import_file
        out: list[dict] = []
        for path in paths:
            entries = await self._scan_one(path, spec, read, use_disk_stream=use_disk_stream)
            out.extend(entries)
        return out

    async def _load_probe(
        self, path: str, spec: dict, read, *, use_disk_stream: bool
    ) -> tuple[FileProbe | None, bytes | None, dict[str, Any] | None]:
        name = _name(path)
        content: bytes | None = None
        if use_disk_stream:
            def _check_and_probe() -> FileProbe:
                target = Path(path)
                if not target.is_file():
                    raise FileNotFoundError(str(target))
                size = target.stat().st_size
                if size > MAX_STREAM_FILE:
                    raise MarketError("invalid_file", t("{path} is larger than 4 GB", path=path))
                return probe_file(path, spec)

            try:
                probe = await in_worker(_check_and_probe)
            except MarketError as exc:
                return None, None, {"file": name, "problem": exc.message}
            except UnicodeDecodeError:
                return None, None, {"file": name, "problem": t("File is not readable UTF-8 text")}
            except OSError as exc:
                return None, None, {"file": name, "problem": t("Cannot be read ({err})", err=exc.strerror or str(exc))}
            except ValueError:
                return None, None, {"file": name, "problem": t("File is not readable CSV, TSV, TXT or Parquet")}
            return probe, None, None

        try:
            content = await read(path)
        except MarketError as exc:
            return None, None, {"file": name, "problem": exc.message}
        except OSError as exc:
            return None, None, {"file": name, "problem": t("Cannot be read ({err})", err=exc.strerror or str(exc))}
        if len(content) > MAX_FILE:
            return None, None, {"file": name, "problem": t("Larger than 512 MB")}
        try:
            probe = await in_worker(probe_file, path, spec, content=content)
        except UnicodeDecodeError:
            return None, None, {"file": name, "problem": t("File is not readable UTF-8 text")}
        except (ValueError, OSError):
            return None, None, {"file": name, "problem": t("File is not readable CSV, TSV, TXT or Parquet")}
        return probe, content, None

    async def _scan_one(self, path: str, spec: dict, read, *, use_disk_stream: bool) -> list[dict]:
        probe, _content, err = await self._load_probe(path, spec, read, use_disk_stream=use_disk_stream)
        if err is not None:
            return [err]
        assert probe is not None
        if probe.problem or probe.mapping is None:
            return [_probe_error_dict(probe, probe.problem or t("Cannot read file columns"))]

        return await in_worker(self._evaluate_probe, probe, spec)

    def _probe_code_groups(
        self, kind: str, market_name: str, calendar: str, timeframe: str | None, code: str, cols: dict[str, np.ndarray]
    ) -> tuple[list[tuple[str, str | None, int]], int, str | None]:
        times, lines = cols["time"], cols["_line"]
        holders = self.market.identity.code_holders(market_name, code)
        groups, h_rej, total_rej = _match_holders(times, lines, market_name, code, holders, MAX_REJECTED)
        first_reason = h_rej[0]["reason"] if h_rej else None
        out: list[tuple[str, str | None, int]] = []
        if kind == "bars":
            assert timeframe is not None
            opens, _closes = _bar_opens_closes(calendar, timeframe, times)
            for inst_id, idx in groups.items():
                keep, d_rej, d_rej_total = _dedupe_bar_opens(opens[idx], lines[idx], _BarDedupState(), MAX_REJECTED)
                total_rej += d_rej_total
                if first_reason is None and d_rej:
                    first_reason = d_rej[0]["reason"]
                kept = int(keep.sum()) if keep is not None else int(len(idx))
                if kept > 0:
                    out.append((code, inst_id, kept))
        else:
            for inst_id, idx in groups.items():
                if len(idx) > 0:
                    out.append((code, inst_id, int(len(idx))))
        return out, total_rej, first_reason

    def _evaluate_probe(self, probe: FileProbe, spec: dict) -> list[dict]:
        assert probe.mapping is not None
        ctx, ctx_err = _resolve_context(probe, spec)
        if ctx_err is not None or ctx is None:
            return [_probe_error_dict(probe, ctx_err or t("Invalid import settings"))]

        chunk = parse_preview_chunk(probe, ctx["file_code"], FastTimeParser(ctx["zone"], ctx["exchange_zone"]), max_rejected=MAX_REJECTED)
        if not chunk.by_code:
            return [_probe_error_dict(probe, t("No readable rows"), rejected=chunk.rejected)]

        kind = probe.mapping.kind
        timeframe = (
            _infer_bars_timeframe(ctx, [c["time"] for c in chunk.by_code.values()], chunk.date_only)
            if kind == "bars"
            else None
        )
        market_name, calendar = ctx["market"], ctx["calendar"]
        preview_groups: list[tuple[str, str | None, int]] = []
        total_rejected = chunk.rejected_total
        first_reason = chunk.rejected[0]["reason"] if chunk.rejected else None

        for raw_code, cols in chunk.by_code.items():
            code, code_err = _normalize_code_for_market(raw_code, market_name)
            if code_err is not None or code is None:
                return [_probe_error_dict(probe, code_err or t("Invalid instrument code"))]
            g_out, g_rej, g_reason = self._probe_code_groups(kind, market_name, calendar, timeframe, code, cols)
            preview_groups.extend(g_out)
            total_rejected += g_rej
            if first_reason is None and g_reason:
                first_reason = g_reason

        if not preview_groups:
            return [_probe_error_dict(probe, first_reason or t("No readable rows"))]

        total_valid = sum(cnt for _, _, cnt in preview_groups)
        estimated = not probe.preview_complete
        detected_map = probe.mapping.detected_dict(probe.columns)
        return [
            {
                "file": probe.name,
                "kind": kind,
                "timeframe": timeframe,
                "market": market_name,
                "code": code,
                "rows": max(cnt, int(round(probe.estimated_rows * (cnt / total_valid)))) if estimated and total_valid > 0 else cnt,
                "estimated": estimated,
                "rejected": total_rejected,
                "instrumentId": inst_id,
                "delimiter": probe.delimiter,
                "hasHeader": probe.has_header,
                "preset": probe.mapping.preset,
                "columns": probe.columns,
                "sampleRows": probe.sample_rows,
                "detectedMapping": detected_map,
                "fileBytes": probe.file_bytes,
            }
            for code, inst_id, cnt in preview_groups
        ]

    async def import_files(self, paths: list[str], spec: dict, read) -> dict:
        use_disk_stream = read is None or read is read_import_file
        import_id = _import_id(spec.get("name"))
        result: dict[str, Any] = {
            "importId": import_id,
            "rows": 0,
            "instruments": 0,
            "matched": 0,
            "unmatched": [],
            "rejectedRows": [],
            "deletedBytes": 0,
            "rejectedCount": 0,
            "unmatchedCount": 0,
        }
        files: list[dict[str, Any]] = []
        seen_instruments: set[str] = set()
        transactions: dict[SeriesKey, ReplaceTransaction] = {}
        bar_states: dict[SeriesKey, _BarDedupState] = {}
        tick_states: dict[SeriesKey, _TickSpanState] = {}
        created_listings: dict[tuple[str, str], str] = {}
        matched_recorded: set[tuple[str, str]] = set()
        unmatched_recorded: set[tuple[str, str]] = set()

        def record_rejected(filename: str, line: int, reason: str) -> None:
            result["rejectedCount"] += 1
            if len(result["rejectedRows"]) < MAX_REJECTED:
                result["rejectedRows"].append({"line": line, "reason": f"{filename}: {reason}"[:200]})

        try:
            for path in paths:
                probe, content, err = await self._load_probe(path, spec, read, use_disk_stream=use_disk_stream)
                if err is not None:
                    record_rejected(err["file"], 0, err["problem"])
                    files.append(err)
                    continue
                assert probe is not None
                if probe.problem or probe.mapping is None:
                    prob = probe.problem or t("Cannot read file columns")
                    record_rejected(probe.name, 0, prob)
                    files.append(_probe_error_dict(probe, prob))
                    continue

                ctx, ctx_err = _resolve_context(probe, spec)
                if ctx_err is not None or ctx is None:
                    prob = ctx_err or t("Invalid import settings")
                    record_rejected(probe.name, 0, prob)
                    files.append(_probe_error_dict(probe, prob))
                    continue

                file_outcome = await in_worker(
                    self._stream_import_one,
                    probe,
                    content,
                    ctx,
                    import_id,
                    transactions,
                    bar_states,
                    tick_states,
                    created_listings,
                    matched_recorded,
                    unmatched_recorded,
                    result,
                )
                if file_outcome["problem"] is not None:
                    if not file_outcome["recorded_rejected"]:
                        record_rejected(probe.name, 0, file_outcome["problem"])
                    files.append({"file": probe.name, "problem": file_outcome["problem"]})
                else:
                    for item in file_outcome["series_summaries"]:
                        seen_instruments.add(item["instrumentId"])
                        files.append(item)

            if not transactions:
                raise MarketError(
                    "invalid_file",
                    t("No file held rows Market could read"),
                    details={"rejectedRows": result["rejectedRows"]},
                )

            def _commit_all() -> int:
                total = 0
                for key, tx in transactions.items():
                    ptr = tx.commit()
                    if ptr:
                        total += int(ptr.get("rows") or 0)
                    seen_instruments.add(key.instrument_id)
                return total

            result["rows"] = await in_worker(_commit_all)
            for inst_id in seen_instruments:
                self.market.instrument_changed(inst_id)
            result["instruments"] = len(seen_instruments)
            await in_worker(
                self.imports.write,
                import_id,
                {
                    "importId": import_id,
                    "name": spec.get("name") or _default_name(paths),
                    "spec": spec,
                    "files": files,
                    "createdAt": str(now_ns()),
                    "rows": result["rows"],
                },
            )
            return result
        except BaseException:
            for tx in transactions.values():
                if not tx._closed:
                    tx.abort()
            raise

    def _ensure_instrument(
        self,
        matched_inst_id: str | None,
        market_name: str,
        code: str,
        first_ts: int,
        import_id: str,
        file_label: str,
        created_listings: dict[tuple[str, str], str],
        matched_recorded: set[tuple[str, str]],
        unmatched_recorded: set[tuple[str, str]],
        result: dict[str, Any],
    ) -> str:
        if matched_inst_id is not None:
            if (file_label, matched_inst_id) not in matched_recorded:
                matched_recorded.add((file_label, matched_inst_id))
                result["matched"] += 1
            self.market.identity.observe_first_bar(matched_inst_id, first_ts)
            return matched_inst_id
        listing_key = (market_name, code)
        inst_id = created_listings.get(listing_key)
        if inst_id is not None:
            self.market.identity.observe_first_bar(inst_id, first_ts)
            return inst_id
        inst_id = self._new_listing(market_name, code, first_ts, import_id)
        created_listings[listing_key] = inst_id
        if listing_key not in unmatched_recorded:
            unmatched_recorded.add(listing_key)
            result["unmatchedCount"] += 1
            if len(result["unmatched"]) < 50:
                result["unmatched"].append(code[:32])
        return inst_id

    def _stage_bars_group(
        self,
        inst_id: str,
        timeframe: str,
        import_id: str,
        cols: dict[str, np.ndarray],
        opens: np.ndarray,
        closes: np.ndarray,
        lines: np.ndarray,
        idx: np.ndarray,
        transactions: dict[SeriesKey, ReplaceTransaction],
        bar_states: dict[SeriesKey, _BarDedupState],
        result: dict[str, Any],
        add_rejected,
    ) -> int:
        record = self.market.identity.record(inst_id)
        session_scope = default_session_scope(MarketInstrument.from_wire(record))
        skey = SeriesKey(inst_id, "ohlcv", "last", session_scope, timeframe, import_id)
        tx = transactions.get(skey)
        if tx is None:
            tx = self.market.store.begin_replace(skey, f"import:{import_id}")
            transactions[skey] = tx
        bstate = bar_states.setdefault(skey, _BarDedupState())

        sub_opens, sub_closes = opens[idx], closes[idx]
        keep, d_rej, d_rej_total = _dedupe_bar_opens(
            sub_opens,
            lines[idx],
            bstate,
            max(1, MAX_REJECTED - len(result["rejectedRows"])),
            prior_times_fn=tx.staged_times,
        )
        if d_rej_total:
            add_rejected(d_rej, d_rej_total)
        if keep is not None:
            if not bool(keep.any()):
                return 0
            idx, sub_opens, sub_closes = idx[keep], sub_opens[keep], sub_closes[keep]

        out_cols: dict[str, np.ndarray] = {
            "time": sub_opens,
            "close_time": sub_closes,
            "open": cols["open"][idx],
            "high": cols["high"][idx],
            "low": cols["low"][idx],
            "close": cols["close"][idx],
            "volume": cols["volume"][idx],
        }
        if "spread" in cols:
            out_cols["spread"] = cols["spread"][idx]
        out_cols = bars.sort_unique(out_cols)
        spans = _contiguous_spans(out_cols["time"], out_cols["close_time"], timeframe, prev_end=bstate.prev_end)
        bstate.prev_end = int(out_cols["close_time"][-1])
        tx.write_staged(out_cols, fetched=spans)
        return bars.length(out_cols)

    def _stage_ticks_group(
        self,
        inst_id: str,
        kind: str,
        import_id: str,
        cols: dict[str, np.ndarray],
        idx: np.ndarray,
        transactions: dict[SeriesKey, ReplaceTransaction],
        tick_states: dict[SeriesKey, _TickSpanState],
    ) -> int:
        skey = SeriesKey(inst_id, kind, "last", "continuous", None, import_id)
        tx = transactions.get(skey)
        if tx is None:
            tx = self.market.store.begin_replace(skey, f"import:{import_id}")
            transactions[skey] = tx
        tstate = tick_states.setdefault(skey, _TickSpanState())
        if kind == "quotes":
            out_cols = {"time": cols["time"][idx], "bid": cols["bid"][idx], "ask": cols["ask"][idx], "flags": cols["flags"][idx]}
        else:
            out_cols = {"time": cols["time"][idx], "price": cols["price"][idx], "size": cols["size"][idx], "side": cols["side"][idx]}
        spans, last_end = _tick_spans(out_cols["time"], prev_end=tstate.prev_end)
        tstate.prev_end = last_end
        tx.write_staged(out_cols, fetched=spans)
        return bars.length(out_cols)

    def _resolve_stream_timeframe(self, probe: FileProbe, ctx: dict[str, Any], time_parser: FastTimeParser) -> str | None:
        if probe.mapping is None or probe.mapping.kind != "bars":
            return None
        if ctx["explicit_tf"] is not None:
            return ctx["explicit_tf"]
        preview = parse_preview_chunk(probe, ctx["file_code"], time_parser, max_rejected=1)
        if not preview.by_code:
            return None
        return _infer_bars_timeframe(ctx, [c["time"] for c in preview.by_code.values()], preview.date_only)

    def _stream_import_one(
        self,
        probe: FileProbe,
        content: bytes | None,
        ctx: dict[str, Any],
        import_id: str,
        transactions: dict[SeriesKey, ReplaceTransaction],
        bar_states: dict[SeriesKey, _BarDedupState],
        tick_states: dict[SeriesKey, _TickSpanState],
        created_listings: dict[tuple[str, str], str],
        matched_recorded: set[tuple[str, str]],
        unmatched_recorded: set[tuple[str, str]],
        result: dict[str, Any],
    ) -> dict[str, Any]:
        assert probe.mapping is not None
        kind = probe.mapping.kind
        market_name, calendar, file_code = ctx["market"], ctx["calendar"], ctx["file_code"]
        time_parser = FastTimeParser(ctx["zone"], ctx["exchange_zone"])
        timeframe = self._resolve_stream_timeframe(probe, ctx, time_parser)

        holder_cache: dict[str, list[tuple[int, int | None, str]]] = {}
        file_rejected_count = 0
        file_series_rows: dict[tuple[str, str], int] = {}
        first_error_reason: str | None = None

        def add_rejected(items: list[dict[str, Any]], total: int) -> None:
            nonlocal file_rejected_count, first_error_reason
            file_rejected_count += total
            result["rejectedCount"] += total
            for item in items:
                if first_error_reason is None:
                    first_error_reason = item["reason"]
                if len(result["rejectedRows"]) < MAX_REJECTED:
                    result["rejectedRows"].append({"line": item["line"], "reason": f"{probe.name}: {item['reason']}"[:200]})

        for chunk in iter_file_chunks(
            probe, file_code, time_parser, content=content, chunk_rows=CHUNK_ROWS,
            max_rejected=max(1, MAX_REJECTED - len(result["rejectedRows"])),
        ):
            if chunk.rejected_total:
                add_rejected(chunk.rejected, chunk.rejected_total)
            if not chunk.by_code:
                continue
            if kind == "bars" and timeframe is None:
                timeframe = normalize_timeframe(common_gap_timeframe([c["time"] for c in chunk.by_code.values()], chunk.date_only))

            for raw_code, cols in chunk.by_code.items():
                code, code_err = _normalize_code_for_market(raw_code, market_name)
                if code_err is not None or code is None:
                    return {"problem": code_err or t("Invalid instrument code"), "recorded_rejected": False, "series_summaries": []}
                holders = holder_cache.setdefault(code, self.market.identity.code_holders(market_name, code))
                groups, h_rej, h_rej_total = _match_holders(
                    cols["time"], cols["_line"], market_name, code, holders, max(1, MAX_REJECTED - len(result["rejectedRows"]))
                )
                if h_rej_total:
                    add_rejected(h_rej, h_rej_total)
                if not groups:
                    continue
                opens, closes = _bar_opens_closes(calendar, timeframe, cols["time"]) if kind == "bars" and timeframe else (None, None)
                for matched_inst_id, idx in groups.items():
                    inst_id = self._ensure_instrument(
                        matched_inst_id, market_name, code, int(cols["time"][idx].min()), import_id, probe.name,
                        created_listings, matched_recorded, unmatched_recorded, result,
                    )
                    if kind == "bars":
                        assert timeframe is not None and opens is not None and closes is not None
                        written = self._stage_bars_group(
                            inst_id, timeframe, import_id, cols, opens, closes, cols["_line"], idx,
                            transactions, bar_states, result, add_rejected,
                        )
                    else:
                        written = self._stage_ticks_group(inst_id, kind, import_id, cols, idx, transactions, tick_states)
                    if written > 0:
                        file_series_rows[(code, inst_id)] = file_series_rows.get((code, inst_id), 0) + written

        if not file_series_rows:
            return {"problem": first_error_reason or t("No readable rows"), "recorded_rejected": file_rejected_count > 0, "series_summaries": []}
        summaries = [
            {"file": probe.name, "kind": kind, "code": code, "instrumentId": inst_id, "timeframe": timeframe, "rows": row_cnt, "rejected": file_rejected_count}
            for (code, inst_id), row_cnt in file_series_rows.items()
        ]
        return {"problem": None, "recorded_rejected": True, "series_summaries": summaries}

    def _new_listing(self, market: str, code: str, first: int, import_id: str) -> str:
        asset_class = "fx" if market == "FX" else "equity"
        return self.market.identity.upsert_listings(
            market,
            [{"code": code, "codeFrom": str(first), "assetClass": asset_class, "name": None}],
            source=f"import:{import_id}",
        )[0]

    # ── delete ──────────────────────────────────────────────────────────────

    async def delete(self, operation: dict) -> dict:
        from .research import MULTI_SOURCE_KINDS, parse_doc_key

        store = self.market.store
        environment = operation.get("environment", "production")
        keys: list[SeriesKey] = []
        actions: list[str] = []
        research_deletes: list[tuple[str, str]] = []
        deleted_inst_ids: set[str] = set()
        if operation.get("importId"):
            if environment != "production":
                raise MarketError("invalid_input", t("Imported datasets do not belong to exchange test environments"))
            keys = [key for key in store.keys() if key.import_id == operation["importId"]]
            if not keys and self.imports.read(operation["importId"]) is None:
                raise MarketError("not_found", t("No import {importId}", importId=operation["importId"]))
        elif operation.get("sourceId"):
            source = operation["sourceId"]
            keys = [key for key in store.keys(environment=environment) if (store.pointer(key) or {}).get("source") == source]
            if environment == "production":
                actions = [
                    i
                    for i in self.market.actions.documents.ids()
                    if self.market.actions.read(i).get("source") == source
                ]
                for r_kind, doc_store in self.market.research.documents.items():
                    for raw_key in list(doc_store.ids()):
                        inst_part, src_part = parse_doc_key(raw_key) if r_kind in MULTI_SOURCE_KINDS else (raw_key, None)
                        matched = src_part == source
                        if not matched:
                            doc = doc_store.read_uncached(raw_key)
                            matched = doc is not None and doc.get("source") == source
                        if matched:
                            research_deletes.append((r_kind, raw_key))
                            deleted_inst_ids.add(inst_part)
        elif operation.get("market") or operation.get("venue"):
            wanted = operation.get("kinds")
            if not wanted:
                raise MarketError("invalid_input", t("Deleting by market or venue requires kinds"))
            target_market = str(operation.get("market") or "").strip()
            target_venue = str(operation.get("venue") or "").strip()

            def _matches_scope(rec: dict | None) -> bool:
                if rec is None:
                    return False
                rec_venue = str(rec.get("venueId") or "")
                if target_venue:
                    tv_low = target_venue.lower()
                    if tv_low == "mt5:*":
                        if not rec_venue.lower().startswith("mt5:"):
                            return False
                    elif rec_venue.lower() != tv_low:
                        return False
                if target_market:
                    tm_low = target_market.lower()
                    if tm_low == "crypto":
                        if rec.get("identityVersion") != 1 and str(rec.get("assetClass") or "").lower() != "crypto":
                            return False
                    elif tm_low in ("mt5", "mt5:*"):
                        if not rec_venue.lower().startswith("mt5:"):
                            return False
                    elif rec_venue.lower() != tm_low:
                        return False
                return True

            rec_cache: dict[str, dict | None] = {}
            for key in store.keys(environment=environment):
                if key.import_id:
                    continue
                if not any(_kind_matches(item, key) for item in wanted):
                    continue
                if key.instrument_id not in rec_cache:
                    rec_cache[key.instrument_id] = self.market.identity.record(key.instrument_id)
                if _matches_scope(rec_cache[key.instrument_id]):
                    keys.append(key)
            if environment == "production" and any(item["kind"] == "actions" for item in wanted):
                for inst_id in self.market.actions.documents.ids():
                    if inst_id not in rec_cache:
                        rec_cache[inst_id] = self.market.identity.record(inst_id)
                    if _matches_scope(rec_cache[inst_id]):
                        actions.append(inst_id)
            if environment == "production":
                wanted_research = {item["kind"] for item in wanted if item["kind"] in self.market.research.documents}
                for r_kind in wanted_research:
                    doc_store = self.market.research.documents[r_kind]
                    for raw_key in list(doc_store.ids()):
                        inst_part = parse_doc_key(raw_key)[0] if r_kind in MULTI_SOURCE_KINDS else raw_key
                        if inst_part not in rec_cache:
                            rec_cache[inst_part] = self.market.identity.record(inst_part)
                        if _matches_scope(rec_cache[inst_part]):
                            research_deletes.append((r_kind, raw_key))
                            deleted_inst_ids.add(inst_part)
        else:
            wanted = operation.get("kinds") or [{"kind": "bars"}]
            symbols = operation.get("symbols")
            if not symbols:
                derived_only = bool(wanted) and all(
                    item.get("kind") == "derived_value" and item.get("provider") and item.get("key")
                    for item in wanted
                )
                if not derived_only:
                    raise MarketError("invalid_input", t("Name symbols, market/venue with kinds, an importId or a sourceId"))
                for key in store.keys(environment=environment):
                    if key.import_id:
                        continue
                    if any(_kind_matches(item, key) for item in wanted):
                        keys.append(key)
            else:
                for symbol in symbols:
                    if derived.is_derived_storage_id(symbol):
                        for key in store.keys(symbol, environment=environment):
                            if not key.import_id and any(_kind_matches(item, key) for item in wanted):
                                keys.append(key)
                        continue
                    matched_global = next(
                        (
                            item
                            for item in wanted
                            if item.get("kind") == "derived_value"
                            and item.get("provider")
                            and item.get("key")
                            and derived.is_global_instrument({"instrumentId": symbol}, item["provider"], item["key"])
                        ),
                        None,
                    )
                    if matched_global is not None:
                        for key in store.keys(derived.global_storage_id(matched_global["provider"]), environment=environment):
                            if not key.import_id and any(_kind_matches(item, key) for item in wanted):
                                keys.append(key)
                        continue
                    record = (
                        self.market.identity.record(symbol)
                        if symbol.startswith(("vi1_", "vi2_"))
                        else None
                    )
                    if record is None:
                        record = (await self.market.instruments.resolve({"text": symbol, "environment": environment}))["instrument"]
                    for key in store.keys(record["instrumentId"], environment=environment):
                        if key.import_id:
                            continue
                        if any(_kind_matches(item, key) for item in wanted):
                            keys.append(key)
                    for item in wanted:
                        if item.get("kind") != "derived_value" or not item.get("provider") or not item.get("key"):
                            continue
                        resolved = self.market.registry.resolve_derived(
                            record, item["provider"], item["key"], item.get("timeframe"), include_unusable=True
                        )
                        extra_ids = (
                            [resolved.storage_instrument_id]
                            if resolved is not None
                            else derived.candidate_storage_ids(record, item["provider"], item["key"])
                        )
                        for sid in extra_ids:
                            if sid == record["instrumentId"]:
                                continue
                            for key in store.keys(sid, environment=environment):
                                if not key.import_id and _kind_matches(item, key):
                                    keys.append(key)
                    if environment == "production" and any(item["kind"] == "actions" for item in wanted):
                        actions.append(record["instrumentId"])
                    if environment == "production":
                        wanted_research = {item["kind"] for item in wanted if item["kind"] in self.market.research.documents}
                        inst_id = record["instrumentId"]
                        for r_kind in wanted_research:
                            if r_kind in MULTI_SOURCE_KINDS:
                                raw_keys = list(self.market.research._doc_ids_for(inst_id, r_kind))
                                if inst_id not in raw_keys and self.market.research.documents[r_kind].read(inst_id) is not None:
                                    raw_keys.append(inst_id)
                                for raw_key in raw_keys:
                                    research_deletes.append((r_kind, raw_key))
                                    deleted_inst_ids.add(inst_id)
                            elif self.market.research.documents[r_kind].read(inst_id) is not None:
                                research_deletes.append((r_kind, inst_id))
                                deleted_inst_ids.add(inst_id)
        keys = list(dict.fromkeys(keys))
        deleted = 0
        for key in keys:
            pointer = store.pointer(key) or {}
            deleted += int(pointer.get("bytes") or 0)
            await in_worker(store.delete, key)
            self.market.sessions.series_replaced(key)
            self.market.instrument_changed(key.instrument_id)
        for instrument_id in dict.fromkeys(actions):
            action_path = self.market.actions.documents.root / f"{instrument_id}.json"
            if action_path.is_file():
                deleted += action_path.stat().st_size
            await in_worker(self.market.actions.documents.delete, instrument_id)
            if self.market.actions.on_commit is not None:
                self.market.actions.on_commit(instrument_id)
            deleted_inst_ids.add(instrument_id)
        touched_fin_ids: set[str] = set()
        touched_sh_ids: set[str] = set()
        for r_kind, raw_key in dict.fromkeys(research_deletes):
            doc_store = self.market.research.documents[r_kind]
            doc_path = doc_store.root / f"{raw_key}.json"
            if doc_path.is_file():
                deleted += doc_path.stat().st_size
            await in_worker(doc_store.delete, raw_key)
            inst_part = parse_doc_key(raw_key)[0] if r_kind in MULTI_SOURCE_KINDS else raw_key
            if r_kind == "financials":
                raw_path = self.market.research.financials_raw.root / f"{raw_key}.json"
                if raw_path.is_file():
                    deleted += raw_path.stat().st_size
                await in_worker(self.market.research.financials_raw.delete, raw_key)
                touched_fin_ids.add(inst_part)
            elif r_kind == "shares":
                touched_sh_ids.add(inst_part)
        for inst_id in touched_fin_ids:
            if self.market.research.on_financials_commit is not None:
                self.market.research.on_financials_commit(inst_id)
        for inst_id in touched_sh_ids:
            if self.market.research.on_shares_commit is not None:
                self.market.research.on_shares_commit(inst_id)
        if operation.get("importId"):
            await in_worker(self.imports.delete, operation["importId"])
        return {
            "importId": operation.get("importId"),
            "rows": 0,
            "instruments": len({k.instrument_id for k in keys} | deleted_inst_ids),
            "matched": 0,
            "unmatched": [],
            "rejectedRows": [],
            "deletedBytes": deleted,
            "rejectedCount": 0,
            "unmatchedCount": 0,
        }


def _contiguous_spans(
    times: np.ndarray,
    close_times: np.ndarray,
    timeframe: str,
    *,
    prev_end: int | None = None,
) -> list[tuple[int, int]]:
    """Split imported bars into contiguous fetched spans so multi-week/multi-month internal gaps stay visible."""
    if not len(times):
        return []
    step = timeframe_nanoseconds(timeframe) or DAY_NS
    threshold = max(10 * step, 14 * DAY_NS) if step >= DAY_NS else max(10 * step, 5 * DAY_NS)
    spans: list[tuple[int, int]] = []
    first_t = int(times[0])
    start = prev_end if (prev_end is not None and first_t >= prev_end and (first_t - prev_end) <= threshold) else first_t
    if len(times) == 1:
        return [(start, int(close_times[0]))]

    # Vectorized gap detection (100x faster than Python loop on 200k-row chunks!)
    gaps = np.flatnonzero((times[1:] - close_times[:-1]) > threshold)
    if not len(gaps):
        return [(start, int(close_times[-1]))]

    for g in gaps.tolist():
        spans.append((start, int(close_times[g])))
        start = int(times[g + 1])
    spans.append((start, int(close_times[-1])))
    return spans


def _tick_spans(times: np.ndarray, *, prev_end: int | None = None) -> tuple[list[tuple[int, int]], int]:
    """Compute contiguous [start, end + 1) fetched spans for quotes/trades ticks."""
    if not len(times):
        return [], prev_end or 0
    ordered = times if (len(times) == 1 or bool(np.all(times[1:] >= times[:-1]))) else np.sort(times)
    threshold = 5 * DAY_NS
    first_t = int(ordered[0])
    start = prev_end if (prev_end is not None and first_t >= prev_end and (first_t - prev_end) <= threshold) else first_t
    if len(ordered) == 1:
        end = int(ordered[0]) + 1
        return [(start, end)], end

    gaps = np.flatnonzero((ordered[1:] - ordered[:-1]) > threshold)
    if not len(gaps):
        end = int(ordered[-1]) + 1
        return [(start, end)], end

    spans: list[tuple[int, int]] = []
    for g in gaps.tolist():
        spans.append((start, int(ordered[g]) + 1))
        start = int(ordered[g + 1])
    end = int(ordered[-1]) + 1
    spans.append((start, end))
    return spans, end


def _kind_matches(item: dict, key: SeriesKey) -> bool:
    kind = item["kind"]
    if kind == "bars":
        if key.capability != "ohlcv":
            return False
        if item.get("timeframe") and item["timeframe"] != key.timeframe:
            return False
        if item.get("priceBasis") and item["priceBasis"] != key.price_basis:
            return False
        return True
    if kind == "derived_value":
        if key.capability != "derived_value":
            return False
        if item.get("provider") and item["provider"] != key.provider:
            return False
        if item.get("key") and item["key"] != key.key:
            return False
        if item.get("timeframe") and item["timeframe"] != key.timeframe:
            return False
        return True
    if key.capability != kind:
        return False
    if item.get("timeframe") and item["timeframe"] != key.timeframe:
        return False
    return True


def _import_id(name: str | None) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")[:24]
    return (slug + "-" if slug else "") + uuid.uuid4().hex[:8]


def _default_name(paths: list[str]) -> str:
    folders = {str(Path(path.replace("\\", "/")).parent) for path in paths}
    return folders.pop() if len(folders) == 1 and folders != {"."} else _name(paths[0])
