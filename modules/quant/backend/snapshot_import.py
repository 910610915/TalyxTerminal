"""2-step CSV/Parquet preview & import into the 3-table immutable snapshot library.

Security & correctness invariants:
- Identity-neutral hard boundary (NO ``origin == "ai"`` or ``call.caller.ai`` checks):
  public calls MUST resolve inside ``workspace_root`` (``target.resolve(strict=True).is_relative_to(ws_root)``),
  rejecting escaping links and private storage. The platform may grant one managed workspace inside its data root.
- Notebook ``run_token`` exception: when ``call.caller.run["id"]`` is present, files inside
  ``<dataDir>/run-staging/<run_id>/`` (never system TEMP) are allowed and deleted on consumption.
- Controlled desktop-session private routes pass ``allow_outside_workspace=True`` using the same engine.
- Anti-TOCTOU: ``previewId`` binds ``(workspaceId, resolved_path, sha256, size, config)``; workspace
  mismatch or file mutation between preview and publish raises ``ContractError("conflict", ...)``.
- Anti-lookahead: missing ``availableAt`` NEVER defaults to UTC midnight; requires ``closeAt``
  or ``openAt`` looked up from Market ``calendar.sessions``; non-trading days align to ``previous_close``
  or raise ``invalid_input`` when ``nonTradingDay == "error"``.
- Point-in-time symbol resolution calls ``market.instruments.get`` with row date ``at``.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
import time
from bisect import bisect_left
from datetime import date as dt_date
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import numpy as np
import pandas as pd
from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from . import ai_views, research_calendar

MAX_IMPORT_BYTES = 256 * 1024 * 1024  # 256 MiB default cap
ALLOWED_SUFFIXES = frozenset({".csv", ".parquet"})
def run_staging_dir(data_dir: Path, call) -> Path | None:
    """Return the per-run private staging dir ``<dataDir>/run-staging/<run_id>/`` for a Notebook ``run_token`` call."""
    if call is None:
        return None
    caller = getattr(call, "caller", None)
    run_info = getattr(caller, "run", None) if caller is not None else None
    if isinstance(run_info, dict) and run_info.get("id"):
        run_id = str(run_info["id"]).strip()
        if run_id and "/" not in run_id and "\\" not in run_id and ".." not in run_id:
            return Path(data_dir) / "run-staging" / run_id
    return None


def resolve_import_path(
    file_path: str,
    *,
    workspace_root: Path | None,
    data_dir: Path,
    run_staging_root: Path | None = None,
    allow_outside_workspace: bool = False,
    desktop_upload: Path | None = None,
    max_bytes: int = MAX_IMPORT_BYTES,
) -> tuple[Path, bool]:
    """Resolve and strictly validate a local import file path.

    Returns ``(resolved_path, is_staging)``.
    """
    if not isinstance(file_path, str) or not file_path.strip():
        raise ContractError("invalid_input", t("filePath must be a non-empty file path."))

    raw = Path(file_path)
    if not raw.is_absolute() and workspace_root is not None:
        raw = Path(workspace_root) / raw

    def _check_boundary(candidate: Path) -> bool:
        """Enforce workspace/staging/data-dir boundaries before inspecting host path metadata."""
        if allow_outside_workspace:
            if candidate != raw.absolute():
                raise ContractError("permission_denied", t("Choose the file again."))
            if candidate == desktop_upload:
                return False
        data_root = Path(data_dir).resolve()
        staging_parent = (data_root / "run-staging").resolve()

        if run_staging_root is not None:
            try:
                staging_resolved = Path(run_staging_root).resolve()
            except OSError:
                staging_resolved = None
            if (
                staging_resolved is not None
                and staging_parent == data_root / "run-staging"
                and staging_resolved == Path(run_staging_root).absolute()
                and staging_resolved.is_relative_to(staging_parent)
                and staging_resolved != staging_parent
                and candidate.is_relative_to(staging_resolved)
            ):
                return True

        if candidate.is_relative_to(data_root):
            raise ContractError("permission_denied", t("Access to Quant private data storage is denied."))
        ws_root = None
        if not allow_outside_workspace:
            if workspace_root is None:
                raise ContractError("permission_denied", t("No workspace directory is bound for this import."))
            # The platform returns a canonical absolute grant. Never follow a replaced
            # workspace folder (for instance a junction to a different workspace).
            try:
                ws_root = Path(workspace_root).resolve(strict=True)
            except OSError as error:
                raise ContractError("permission_denied", t("Workspace directory does not exist.")) from error
            if ws_root != Path(workspace_root).absolute() or not candidate.is_relative_to(ws_root):
                raise ContractError("permission_denied", t("File must reside inside the current workspace directory."))

        talyx_data_env = os.environ.get("TALYX_DATA_DIR")
        if talyx_data_env:
            data = Path(talyx_data_env).resolve()
            # Isolated installs place user workspaces beside platform storage. Only
            # the exact folder granted above may be read, never the workspace tree.
            if candidate.is_relative_to(data) and (ws_root is None or ws_root.parent != data / "workspaces"):
                raise ContractError("permission_denied", t("Access to platform private data storage is denied."))
        return False

    # Enforce security boundary FIRST before revealing existence/type/size of host paths.
    try:
        pre_target = raw.resolve(strict=False)
    except OSError as error:
        raise ContractError("permission_denied", t("File must reside inside the current workspace directory.")) from error
    _check_boundary(pre_target)

    if not os.path.lexists(raw):
        raise ContractError("not_found", t("File does not exist: {path}", path=file_path))

    try:
        target = raw.resolve(strict=True)
    except OSError as error:
        raise ContractError("not_found", t("File cannot be resolved: {path}", path=file_path)) from error

    # Re-check boundary on strict resolved target (guards symlinks / junctions).
    is_staging = _check_boundary(target)

    if not target.is_file():
        raise ContractError("invalid_input", t("Target path must be a regular file."))

    if target.suffix.lower() not in ALLOWED_SUFFIXES:
        raise ContractError("invalid_input", t("Only .csv and .parquet files are supported for snapshot import."))

    file_size = target.stat().st_size
    if file_size > max_bytes:
        raise ContractError(
            "too_large",
            t("Import file exceeds the {limit} MB limit.", limit=max_bytes // (1024 * 1024)),
        )

    return target, is_staging


def _read_tabular_file(path: Path, limit: int):
    # The digest and the parsed frame must describe the very same bytes.
    try:
        with path.open("rb") as stream:
            stat = os.fstat(stream.fileno())
            raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise ContractError("too_large", t("Import file exceeds the {limit} MB limit.", limit=limit // (1024 * 1024)))
        frame = (pd.read_parquet(BytesIO(raw)) if path.suffix.lower() == ".parquet"
                 else pd.read_csv(BytesIO(raw), dtype=str, keep_default_na=False))
    except (OSError, ValueError, UnicodeError) as error:
        raise ContractError("invalid_input", t("Cannot read the selected CSV or Parquet file.")) from error
    return frame.reset_index(drop=True), [stat.st_dev, stat.st_ino, stat.st_size, hashlib.sha256(raw).hexdigest()]


def _parse_stamp(raw, zone, *, allow_day):
    text = str(raw).strip()
    try:
        if allow_day and re.fullmatch(r"[0-9]{4}-?[0-9]{2}-?[0-9]{2}", text):
            return dt_date.fromisoformat(text).isoformat(), None
        if not re.match(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}[ T][0-9]{2}:[0-9]{2}", text):
            raise ValueError(text)
        stamp = pd.Timestamp(text)
        if stamp.tzinfo is None:
            if not zone:
                raise ContractError("invalid_input", t("Include UTC offsets or specify a time zone."))
            stamp = stamp.tz_localize(zone, ambiguous="NaT", nonexistent="NaT")
        if pd.isna(stamp):
            raise ValueError(text)
        day = (stamp.tz_convert(zone) if zone else stamp).date().isoformat()
        return day, stamp.tz_convert("UTC")
    except (ValueError, TypeError, OverflowError) as error:
        raise ContractError("invalid_input", t("Unparseable timestamp: {value}", value=text)) from error


def _parse_frame(frame, config):
    columns = config["columns"]
    needed = {name for name in columns.values() if name}
    missing = needed - set(frame.columns)
    if missing:
        raise ContractError("invalid_input", t("Missing required column(s) in file: {cols}", cols=", ".join(sorted(missing))))
    if frame.empty:
        raise ContractError("invalid_input", t("The import file contains no rows."))
    values = pd.to_numeric(frame[columns["value"]], errors="coerce").astype(float)
    if not np.isfinite(values).all():
        raise ContractError("invalid_input", t("Every imported value must be a finite number."))
    try:
        zone = ZoneInfo(config["timezone"]) if config["timezone"] else None
    except (ZoneInfoNotFoundError, ValueError) as error:
        raise ContractError("invalid_input", t("Unknown time zone.")) from error
    times = [_parse_stamp(v, zone, allow_day=True) for v in frame[columns["date"]]]
    result = pd.DataFrame(times, columns=["date", "eventAt"])
    result["value"] = values
    result["field"] = (frame[columns["field"]].astype(str) if columns.get("field") else
                       "return" if config["kind"] == "strategy_returns" else "value")
    if columns.get("validUntil"):
        if config["kind"] != "signal":
            raise ContractError("invalid_input", t("Expiration applies only to signals."))
        result["validUntil"] = [_parse_stamp(v, zone, allow_day=False)[1] for v in frame[columns["validUntil"]]]
    if columns.get("availableAt"):
        result["availableAt"] = [_parse_stamp(v, zone, allow_day=False)[1] for v in frame[columns["availableAt"]]]
        invalid = [a < e for a, e in zip(result["availableAt"], result["eventAt"], strict=True) if pd.notna(e)]
        if any(invalid):
            raise ContractError("invalid_input", t("Availability cannot precede observation."))
    if config["kind"] == "signal":
        result["input"] = frame[columns["symbol"]].fillna("").astype(str).str.strip()
        if (result["input"] == "").any():
            raise ContractError("invalid_input", t("columns.symbol is required for signal imports."))
    elif (result["eventAt"].notna().any() or result["date"].duplicated().any()
          or not result["field"].eq("return").all() or (result["value"] < -1).any()):
        raise ContractError("invalid_input", t("Expected one finite strategy return per trading day."))
    return result


class PreviewStore:
    """Persistent preview store binding ``previewId -> (workspaceId, resolvedPath, sha256, size, config)``."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._cache: dict[str, dict] = {}

    def put(self, record: dict) -> dict:
        pid = record["previewId"]
        self._cache[pid] = record
        target = self.root / f"{pid}.json"
        tmp = self.root / f".{pid}.tmp"
        tmp.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, target)
        return record

    def get(self, preview_id: str) -> dict | None:
        if not re.fullmatch(r"imp_[0-9a-f]{16}", preview_id):
            return None
        if preview_id in self._cache:
            return self._cache[preview_id]
        path = self.root / f"{preview_id}.json"
        if not path.is_file():
            return None
        loaded = json.loads(path.read_text(encoding="utf-8"))
        self._cache[preview_id] = loaded
        return loaded

    def delete(self, preview_id: str) -> None:
        self._cache.pop(preview_id, None)
        with contextlib.suppress(OSError):
            (self.root / f"{preview_id}.json").unlink(missing_ok=True)


class SnapshotImporter:
    """2-step CSV/Parquet preview & immutable snapshot publisher."""

    def __init__(self, library, *, max_bytes: int = MAX_IMPORT_BYTES):
        self.ctx = library.ctx
        self.library = library
        self.data_dir = library.root.parent
        self.max_bytes = max_bytes
        self.previews = PreviewStore(library.root / "previews")

    def _uploads(self, workspace_id):
        return self.library.root / "uploads" / hashlib.sha256(workspace_id.encode()).hexdigest()

    async def receive_file(self, workspace_id, name, chunks):
        if Path(name).name != name or Path(name).suffix.lower() not in ALLOWED_SUFFIXES or ":" in name:
            raise ContractError("invalid_input", t("Only .csv and .parquet files are supported for snapshot import."))
        root = self._uploads(workspace_id)
        root.mkdir(parents=True, exist_ok=True)
        for old in root.glob("*/*"):
            if old.is_file() and time.time() - old.stat().st_mtime > 86400:
                old.unlink()
                old.parent.rmdir()
        target = root / uuid4().hex / name
        target.parent.mkdir()
        complete = False
        try:
            with target.open("xb") as output:
                async for chunk in chunks:
                    if output.tell() + len(chunk) > self.max_bytes:
                        raise ContractError("too_large", t("Import file exceeds the {limit} MB limit.", limit=self.max_bytes // (1024 * 1024)))
                    output.write(chunk)
            complete = True
            return {"filePath": str(target)}
        finally:
            if not complete:
                target.unlink(missing_ok=True)
                target.parent.rmdir()

    def desktop_path(self, workspace_id, name):
        if not name:
            return False
        path = Path(name)
        return (path.parent.parent == self._uploads(workspace_id)
                and re.fullmatch(r"[a-f0-9]{32}", path.parent.name) is not None and path.resolve() == path)

    async def _workspace_root(self, workspace_id: str) -> Path | None:
        if not workspace_id:
            return None
        folder = await self.ctx.platform.workspace_folder(workspace_id)
        return Path(folder) if folder else None

    async def preview(
        self,
        args: dict,
        *,
        workspace_id: str,
        call=None,
        allow_outside_workspace: bool = False,
    ) -> dict:
        kind = args.get("kind")
        if kind not in ("signal", "strategy_returns"):
            raise ContractError("invalid_input", t("Import kind must be 'signal' or 'strategy_returns'."))
        columns = args.get("columns") or {}
        for req_col in ("date", "value"):
            if not columns.get(req_col):
                raise ContractError("invalid_input", t("columns.{field} is required.", field=req_col))
        if kind == "signal" and not columns.get("symbol"):
            raise ContractError("invalid_input", t("columns.symbol is required for signal imports."))
        if kind == "strategy_returns":
            if not args.get("currency"):
                raise ContractError("invalid_input", t("currency is required when importing strategy_returns."))
            if not args.get("calendarId"):
                raise ContractError("invalid_input", t("calendarId is required when importing strategy_returns."))
            if args.get("netOfCost") is None:
                raise ContractError("invalid_input", t("netOfCost (true/false) is required when importing strategy_returns."))

        timing_rule = args.get("timingRule")
        if not columns.get("availableAt") and timing_rule not in ("closeAt", "openAt"):
            raise ContractError("invalid_input", t("timingRule must be 'closeAt' or 'openAt'."))
        non_trading_day = args.get("nonTradingDay") or "previous_close"
        if non_trading_day not in ("previous_close", "error"):
            raise ContractError("invalid_input", t("nonTradingDay must be 'previous_close' or 'error'."))
        config = {k: args.get(k) for k in ("kind", "columns", "filePath", "timezone", "currency",
                                           "calendarId", "marketHint", "netOfCost", "timingRule")}
        config["nonTradingDay"] = non_trading_day
        if args.get("previewId"):
            preview = self._get(args["previewId"], workspace_id, allow_outside_workspace)
            if preview["config"] != config:
                raise ContractError("conflict", t("Import options changed. Preview the file again."))
            return self._page(preview, args)
        path, staging = await self._path(config, workspace_id, call, allow_outside_workspace)
        raw, fingerprint = await asyncio.to_thread(_read_tabular_file, path, self.max_bytes)
        frame = await asyncio.to_thread(_parse_frame, raw, config)
        dates = frame["date"]
        groups = {"matched": [], "ambiguous": [], "unmatched": []}
        if kind == "signal":
            by_date = {day: set(rows["input"]) for day, rows in frame.groupby("date")}
            results = await self._resolve_symbols_pit(by_date, market_hint=config["marketHint"])
            indexed = {(entry["date"], entry["input"]): (key, entry)
                       for key, entries in zip(groups, results, strict=True) for entry in entries}
            for idx, key in enumerate(zip(dates, frame["input"], strict=True)):
                category, match = indexed[key]
                groups[category].append({**match, "rowKey": f"row:{idx}", "row": idx})
        sessions, aligned = await self._sessions(config, frame, groups["matched"])
        calendars = sorted(sessions)
        record = {
            "previewId": f"imp_{uuid4().hex[:16]}", "workspaceId": workspace_id,
            "resolvedPath": str(path), "fingerprint": fingerprint, "config": config,
            "isStaging": staging, "allowOutsideWorkspace": allow_outside_workspace,
            "createdAt": int(time.time() * 1000), **groups, "alignedNonTrading": aligned,
            "counts": {"rows": len(frame), "start": min(dates), "end": max(dates),
                       "calendarId": ", ".join(calendars), "timingRule": timing_rule,
                       "nonTradingAligned": len(aligned), **{key: len(rows) for key, rows in groups.items()}},
        }
        self.previews.put(record)
        return self._page(record, args)

    async def _path(self, config, workspace_id, call, desktop):
        name = config["filePath"]
        upload = Path(name) if desktop and self.desktop_path(workspace_id, name) else None
        return resolve_import_path(
            name, workspace_root=None if desktop else await self._workspace_root(workspace_id),
            desktop_upload=upload,
            data_dir=self.data_dir, run_staging_root=None if desktop else run_staging_dir(self.data_dir, call),
            allow_outside_workspace=desktop, max_bytes=self.max_bytes,
        )

    @staticmethod
    def _page(preview, args):
        from .public_pages import offset

        categories = ("ambiguous", "unmatched", "alignedNonTrading", "matched")
        entries = [(key, row) for key in categories for row in preview[key]]
        def build(rows, more, total):
            return {"previewId": preview["previewId"], "kind": preview["config"]["kind"],
                    "counts": preview["counts"], "total": total, "nextCursor": str(more) if more is not None else None,
                    **{key: [row for group, row in rows if group == key] for key in categories}}
        return ai_views.page(entries, offset(args), build, limit=args.get("limit", 50))

    def _get(self, pid, workspace_id, desktop):
        preview = self.previews.get(pid)
        if preview is None:
            raise ContractError("not_found", t("Import preview {preview_id} was not found.", preview_id=pid))
        if preview["workspaceId"] != workspace_id or "fingerprint" not in preview:
            raise ContractError("conflict", t("Import preview {preview_id} belongs to another workspace.", preview_id=pid))
        if preview["allowOutsideWorkspace"] != desktop:
            raise ContractError("permission_denied", t("File must reside inside the current workspace directory."))
        return preview

    async def _sessions(self, config, frame, matches):
        calendar_dates = {}
        if config["kind"] == "strategy_returns":
            calendar_dates[config["calendarId"]] = set(frame["date"])
        for match in matches:
            calendar = match["calendarId"]
            if not calendar or (config["calendarId"] and calendar != config["calendarId"]):
                raise ContractError("invalid_input", t("The selected calendar does not match this instrument."))
            calendar_dates.setdefault(calendar, set()).add(match["date"])
        sessions, aligned = {}, []
        for calendar, days in calendar_dates.items():
            sessions[calendar], corrections = await self._compute_session_available_at(
                sorted(days), calendar_id=calendar, timing_rule=config["timingRule"] or "closeAt",
                non_trading_day=config["nonTradingDay"])
            aligned.extend({**row, "calendarId": calendar} for row in corrections)
        return sessions, aligned

    async def _resolve_rows(self, preview, resolutions, skip):
        matches = {row["row"]: row for row in preview["matched"]}
        # A symbol-only choice has one unambiguous scope only on a single day.
        days = {}
        for group in ("ambiguous", "unmatched"):
            for row in preview[group]:
                days.setdefault(row["input"], set()).add(row["date"])
        for group in ("ambiguous", "unmatched"):
            for row in preview[group]:
                choice = resolutions.get(row["rowKey"])
                if choice is None and len(days[row["input"]]) == 1:
                    choice = resolutions.get(row["input"])
                if choice == "skip" or (not choice and skip and group == "unmatched"):
                    continue
                if not choice:
                    raise ContractError("ambiguous" if group == "ambiguous" else "invalid_input",
                                        t("Resolve or skip every unmatched or ambiguous row."),
                                        {"previewId": preview["previewId"], "rowKey": row["rowKey"]})
                if group == "ambiguous":
                    candidate = next((c for c in row["candidates"] if c["instrumentId"] == choice), None)
                else:
                    found, _, _ = await self._resolve_symbols_pit({row["date"]: {choice}}, market_hint=None)
                    candidate = found[0] if found else None
                if not candidate:
                    raise ContractError("invalid_input", t("The selected instrument is unavailable on this date."))
                matches[row["row"]] = {**candidate, "date": row["date"], "input": row["input"]}
        return matches

    async def publish_from_preview(self, *, preview_id, workspace_id, name=None, item_id=None, resolutions=None,
                                   skip_unmatched=False, note=None, call=None, allow_outside_workspace=False):
        preview = self._get(preview_id, workspace_id, allow_outside_workspace)
        cfg = preview["config"]
        matches = await self._resolve_rows(preview, resolutions or {}, skip_unmatched)
        path, staging = await self._path(cfg, workspace_id, call, allow_outside_workspace)
        raw, fingerprint = await asyncio.to_thread(_read_tabular_file, path, self.max_bytes)
        if path != Path(preview["resolvedPath"]) or fingerprint != preview["fingerprint"] or staging != preview["isStaging"]:
            raise ContractError("conflict", t("Source file changed after preview (sha256/size mismatch); run preview again."))
        frame = await asyncio.to_thread(_parse_frame, raw, cfg)
        sessions, aligned = await self._sessions(cfg, frame, matches.values())
        if cfg["kind"] == "signal":
            frame = frame.loc[sorted(matches)].copy()
            if frame.empty:
                raise ContractError("invalid_input", t("No matched rows remain to publish."))
            frame["instrument"] = [matches[i]["instrumentId"] for i in frame.index]
            frame["symbol"] = [matches[i]["displaySymbol"] for i in frame.index]
            frame["calendarId"] = [matches[i]["calendarId"] for i in frame.index]
        else:
            frame["calendarId"] = cfg["calendarId"]
        when = list(zip(frame["calendarId"], frame["date"], strict=True))
        if "availableAt" not in frame:
            frame["availableAt"] = [max(pd.Timestamp(sessions[c][d]), e) if pd.notna(e)
                                    else pd.Timestamp(sessions[c][d])
                                    for (c, d), e in zip(when, frame["eventAt"], strict=True)]
        if "validUntil" in frame and (frame["validUntil"] <= frame["availableAt"]).any():
            raise ContractError("invalid_input", t("Expiration must be later than availability."))
        previous = {(r["calendarId"], r["date"]): r["alignedTo"] for r in aligned}
        frame["date"] = [previous.get((c, d), d) for c, d in when]
        identity = ["date", "instrument", "field", "eventAt"] if matches else ["date"]
        if frame.duplicated(identity).any():
            raise ContractError("invalid_input", t("Duplicate observations. Check dates, fields and instruments."))
        if frame["eventAt"].isna().all():
            frame = frame.drop(columns="eventAt")
        meta = {"note": note, "import": {"filename": path.name, "sha256": fingerprint[3],
                "timingRule": cfg["timingRule"], "nonTradingDay": cfg["nonTradingDay"],
                "nonTradingAligned": len(aligned), "resolutions": resolutions, "skippedRows": len(raw) - len(frame)}}
        receipt = self.library.publish_from_frame(
            kind=cfg["kind"], name=name, item_id=item_id, values=frame, source_kind="import",
            workspace_id=workspace_id, currency=cfg["currency"], calendar_id=", ".join(sorted(sessions)),
            net_of_cost=cfg["netOfCost"], meta=meta)
        if staging:
            path.unlink(missing_ok=True)
        elif allow_outside_workspace and self.desktop_path(workspace_id, path):
            path.unlink(missing_ok=True)
            path.parent.rmdir()
        self.previews.delete(preview_id)
        return receipt

    async def _resolve_symbols_pit(
        self, by_date: dict[str, set[str]], *, market_hint: str | None
    ) -> tuple[list[dict], list[dict], list[dict]]:
        matched: list[dict] = []
        ambiguous: list[dict] = []
        unmatched: list[dict] = []
        seen_ambiguous: set[tuple[str, str]] = set()
        seen_unmatched: set[tuple[str, str]] = set()

        for date_str in sorted(by_date):
            raw_list = sorted(by_date[date_str])
            query_to_raws: dict[str, list[str]] = {}
            queries: list[str] = []
            for sym in raw_list:
                q_sym = f"{market_hint}:{sym}" if (market_hint and ":" not in sym) else sym
                if q_sym not in query_to_raws:
                    query_to_raws[q_sym] = []
                    queries.append(q_sym)
                query_to_raws[q_sym].append(sym)

            for pos in range(0, len(queries), 500):
                batch = queries[pos : pos + 500]
                page_items: list[dict] = []
                cursor: str | None = None
                while True:
                    req = {"symbols": batch, "at": date_str, "limit": 500, **({"cursor": cursor} if cursor else {})}
                    res = await self.ctx.call("market.instruments.get", req)
                    page_rows = list(res.get("items") or [])
                    page_items.extend(page_rows)
                    cursor = res.get("nextCursor")
                    if not cursor:
                        break
                    if not page_rows or cursor != str(len(page_items)) or len(page_items) >= len(batch):
                        raise ContractError("conflict", t("Market returned an incomplete instrument list."))

                by_query: dict[str, list[dict]] = {}
                all_returned: list[dict] = []
                for item in page_items:
                    status = item.get("status")
                    inst = item.get("instrument") if isinstance(item.get("instrument"), dict) else (
                        item if status is None and item.get("instrumentId") else None
                    )
                    key = (
                        item.get("symbol")
                        or item.get("query")
                        or item.get("requested")
                        or (inst.get("displaySymbol") if inst else None)
                        or (inst.get("code") if inst else None)
                        or (inst.get("instrumentId") if inst else None)
                    )
                    if status == "not_found":
                        if key is not None:
                            by_query.setdefault(str(key), [])
                        continue
                    if status == "ambiguous" or item.get("candidates"):
                        cands_list = list(item.get("candidates") or [])
                        if key is not None:
                            by_query[str(key)] = cands_list
                        continue
                    if inst is not None:
                        all_returned.append(inst)
                        if key is not None:
                            by_query.setdefault(str(key), []).append(inst)

                for q_sym in batch:
                    for raw_sym in query_to_raws[q_sym]:
                        cands = by_query.get(q_sym)
                        if cands is None:
                            cands = by_query.get(raw_sym)
                        if cands is None:
                            cands = [
                                inst
                                for inst in all_returned
                                if inst.get("displaySymbol") in (q_sym, raw_sym)
                                or inst.get("symbol") in (q_sym, raw_sym)
                                or inst.get("code") == raw_sym
                                or inst.get("instrumentId") == raw_sym
                            ]
                        # Deduplicate candidates by instrumentId.
                        unique_cands: list[dict] = []
                        seen_ids: set[str] = set()
                        for c in cands:
                            cid = c.get("instrumentId")
                            if cid and cid not in seen_ids:
                                seen_ids.add(cid)
                                unique_cands.append(c)

                        if len(unique_cands) == 1:
                            inst = unique_cands[0]
                            matched.append({
                                "date": date_str,
                                "input": raw_sym,
                                "instrumentId": inst["instrumentId"],
                                "displaySymbol": inst.get("displaySymbol") or raw_sym,
                                "calendarId": inst.get("calendarId"),
                                "market": inst.get("market"),
                            })
                        elif len(unique_cands) > 1:
                            if (date_str, raw_sym) not in seen_ambiguous:
                                seen_ambiguous.add((date_str, raw_sym))
                                ambiguous.append({
                                    "date": date_str,
                                    "input": raw_sym,
                                    "candidates": [
                                        {
                                            "instrumentId": c["instrumentId"],
                                            "displaySymbol": c.get("displaySymbol"),
                                            "name": c.get("name"),
                                            "calendarId": c["calendarId"],
                                            "venueId": c.get("venueId"),
                                        }
                                        for c in unique_cands
                                    ],
                                })
                        else:
                            if (date_str, raw_sym) not in seen_unmatched:
                                seen_unmatched.add((date_str, raw_sym))
                                unmatched.append({"date": date_str, "input": raw_sym})
        return matched, ambiguous, unmatched

    async def _compute_session_available_at(
        self,
        unique_dates: list[str],
        *,
        calendar_id: str,
        timing_rule: str,
        non_trading_day: str,
    ) -> tuple[dict[str, str], list[dict]]:
        first_day = dt_date.fromisoformat(unique_dates[0])
        last_day = dt_date.fromisoformat(unique_dates[-1])
        chunk_start = first_day - timedelta(days=21)
        clock = await research_calendar.trading_sessions(
            self.ctx, calendar_id, chunk_start.isoformat(), last_day.isoformat()
        )
        by_day: dict[str, dict[str, str]] = {
            day: {
                "openAt": pd.Timestamp(open_ms, unit="ms", tz="UTC").isoformat().replace("+00:00", "Z"),
                "closeAt": pd.Timestamp(close_ms, unit="ms", tz="UTC").isoformat().replace("+00:00", "Z"),
            }
            for day, (open_ms, close_ms) in clock["sessions"].items()
        }
        session_days = sorted(by_day)
        if not session_days:
            raise ContractError(
                "invalid_input",
                t("No trading sessions available for calendar {calendar} in the import date range.", calendar=calendar_id),
            )

        out_map: dict[str, str] = {}
        aligned: list[dict] = []
        non_trading_errors: list[str] = []
        for d_str in unique_dates:
            if d_str in by_day:
                out_map[d_str] = by_day[d_str][timing_rule]
            else:
                if non_trading_day == "error":
                    non_trading_errors.append(d_str)
                    continue
                pos = bisect_left(session_days, d_str) - 1
                if pos < 0:
                    raise ContractError(
                        "invalid_input",
                        t("No previous trading session found before non-trading date {date}.", date=d_str),
                    )
                prev_day = session_days[pos]
                out_map[d_str] = by_day[prev_day]["closeAt"]
                aligned.append({"date": d_str, "alignedTo": prev_day, "availableAt": out_map[d_str]})

        if non_trading_errors:
            raise ContractError(
                "invalid_input",
                t(
                    "Import contains non-trading date(s) for calendar {calendar}: {dates}",
                    calendar=calendar_id,
                    dates=", ".join(non_trading_errors[:10]),
                ),
                {"nonTradingDates": non_trading_errors[:50]},
            )
        return out_map, aligned
