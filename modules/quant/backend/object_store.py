"""Decentralized research object & folder store driven by ``AdapterRegistry``.

Supports the 4 peer object kinds: ``"signal"``, ``"allocation"``, ``"strategy"``, ``"notebook"``.
All domain-specific defaults, settings validation, code conversion, and snapshot reference
extraction/rewriting delegate to the registered ``DomainAdapter``.
"""
from __future__ import annotations

import shutil
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from . import changes, code_universe, edit_files
from .domain_registry import OBJECT_KINDS, AdapterRegistry
from .object_params import pick_bindings
from .run_flow import ACTIVE, RUN

OBJECT = "qobject"
FOLDER = "qfolder"


def _clean_name(value: str | None, fallback: str) -> str:
    text = (value or "").strip() or fallback
    if len(text) > 120:
        raise ContractError("invalid_input", t("Object name must be at most 120 characters."))
    return text


def _clean_folder(value: str | None) -> str | None:
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    if len(text) > 80 or "/" in text or "\\" in text:
        raise ContractError("invalid_input", t("Folder name must be 1 to 80 characters without slashes."))
    return text


def _diff_dict(before: dict[str, Any], after: dict[str, Any], prefix: str = "") -> list[dict[str, Any]]:
    diffs: list[dict[str, Any]] = []
    for key in sorted(set(before) | set(after)):
        path = f"{prefix}.{key}" if prefix else str(key)
        old = before.get(key)
        new = after.get(key)
        if old == new:
            continue
        if isinstance(old, dict) and isinstance(new, dict):
            diffs.extend(_diff_dict(old, new, path))
        else:
            diffs.append({"path": path, "from": old, "to": new})
    return diffs


def _merge_settings(current: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    out = dict(current)
    for key, val in patch.items():
        if val is None:
            out.pop(key, None)
        elif isinstance(val, dict) and isinstance(out.get(key), dict):
            out[key] = _merge_settings(out[key], val)
        else:
            out[key] = val
    return out


_UNIVERSE_KEYS = ("symbols", "list", "listId", "index", "universe")
_PERP_ONLY_EXTRAS = frozenset({
    "funding",
    "funding_rate",
    "mark",
    "index",
    "open_interest",
    "long_short_account_ratio",
    "top_trader_account_ratio",
    "top_trader_position_ratio",
    "taker_volume",
})
_STRATEGY_STREAM_RUN_KEYS = ("eventMode", "intrabar", "magnifierTimeframe", "tickKind")


def _clear_freeze_on_stream_mode_change(
    args: dict[str, Any],
    prev_run: dict[str, Any],
    next_run: dict[str, Any],
    next_settings: dict[str, Any],
) -> None:
    """DES-07: Changing stream-shaping execution modes invalidates any pinned freeze unless explicitly re-pinned."""
    if "run" not in args:
        return
    incoming_data = args.get("data")
    if isinstance(incoming_data, dict) and "freezeId" in incoming_data:
        return
    if any(prev_run.get(k) != next_run.get(k) for k in _STRATEGY_STREAM_RUN_KEYS):
        if isinstance(next_settings.get("data"), dict):
            next_settings["data"] = {k: v for k, v in next_settings["data"].items() if k != "freezeId"}
        next_settings.pop("freezeId", None)


def _merge_data_settings(current: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """Merge a ``settings.data`` patch while preserving mutually exclusive universe selectors and clearing stale ``freezeId``."""
    base = dict(current)
    if "listId" in patch:
        patch = dict(patch)
        alias = patch.pop("listId")
        if "list" not in patch:
            patch["list"] = alias
    # Detect which universe selector(s) the incoming patch explicitly activates.
    incoming_active: set[str] = set()
    if isinstance(patch.get("symbols"), list) and (len(patch["symbols"]) > 0 or not any(patch.get(k) for k in ("list", "listId", "index", "universe"))):
        if "symbols" in patch and patch["symbols"] is not None:
            incoming_active.add("symbols")
    if patch.get("list") or patch.get("listId"):
        incoming_active.add("list")
    if isinstance(patch.get("index"), dict) and patch["index"]:
        incoming_active.add("index")
    if patch.get("universe"):
        incoming_active.add("universe")

    # If the patch activates exactly one universe mode, strip stale sibling universe keys before merging.
    if len(incoming_active) == 1:
        active = next(iter(incoming_active))
        for k in _UNIVERSE_KEYS:
            if k == "listId" and active == "list":
                base.pop(k, None)
            elif k != active:
                base.pop(k, None)

    merged = _merge_settings(base, patch)
    # Normalize since/start and until/end aliases symmetrically on write so stale aliases never override edits (DES-09).
    if "since" in patch and "start" not in patch:
        merged.pop("start", None)
    elif "start" in patch and "since" not in patch:
        merged.pop("since", None)
    if "until" in patch and "end" not in patch:
        merged.pop("end", None)
    elif "end" in patch and "until" not in patch:
        merged.pop("until", None)
    # Canonicalize listId -> list so duplicate keys never coexist.
    if merged.get("listId") and not merged.get("list"):
        merged["list"] = merged.pop("listId")
    elif merged.get("list") and "listId" in merged:
        merged.pop("listId", None)
    if merged.get("universe") != "code":
        merged.pop("candidates", None)
    elif isinstance(patch.get("candidates"), dict):
        merged["candidates"] = _merge_data_settings(current.get("candidates") or {}, patch["candidates"])
    # P0-6: Deleting the last rawFinancials entry sends [] or null — clear the key cleanly.
    if "rawFinancials" in patch and not patch["rawFinancials"]:
        merged.pop("rawFinancials", None)
    # Invalidate stale freezeId unless caller explicitly supplied a fresh one in this patch.
    if "freezeId" not in patch:
        merged.pop("freezeId", None)
    return merged


def _merge_run_settings(current: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """Merge a strategy ``settings.run`` patch while dropping stale mutually exclusive execution keys."""
    base = dict(current)
    if "eventMode" in patch and patch["eventMode"] is not None:
        next_em = patch["eventMode"]
        if next_em != "bars" or base.get("eventMode") not in (None, "bars"):
            for key in ("intrabar", "magnifierTimeframe", "tickKind"):
                if key not in patch:
                    base.pop(key, None)
    if "intrabar" in patch:
        next_ib = patch["intrabar"]
        if next_ib in (None, "ohlc"):
            for key in ("magnifierTimeframe", "tickKind"):
                if key not in patch:
                    base.pop(key, None)
        elif next_ib == "magnifier" and "tickKind" not in patch:
            base.pop("tickKind", None)
        elif next_ib == "tick" and "magnifierTimeframe" not in patch:
            base.pop("magnifierTimeframe", None)
    return _merge_settings(base, patch)


class ObjectStore:
    """Workspace-scoped research object & cross-workspace folder store."""

    def __init__(self, ctx, records, registry: AdapterRegistry, library=None):
        self.ctx = ctx
        self.records = records
        self.registry = registry
        self.library = library
        self.recovery_errors = {}
        self.root = records.root / "objects"
        self.root.mkdir(parents=True, exist_ok=True)

    @property
    def references(self):
        return self.library.store if self.library is not None else None

    async def recover(self):
        for (identity,) in self.records.db.execute("SELECT object_id FROM edit_journal").fetchall():
            try:
                await edit_files.recover(self.records, self.ctx, identity, self.references)
            except ContractError as error:
                if not error.details or not error.details.get("recoveryRequired"):
                    raise
                # Surface this project's recovery record without preventing other
                # workspaces from opening after an external edit during a crash.
                self.recovery_errors[identity] = error.details
            else:
                self.recovery_errors.pop(identity, None)
        for project in (self.records.root / "removed-projects").glob("*"):
            self._finish_delete(project.name)

    def publish(self, record: dict[str, Any]) -> None:
        self.ctx.publish(
            "object_changed",
            {
                "objectId": record["id"],
                "kind": record["kind"],
                "workspaceId": record["workspaceId"],
                "version": int(record.get("version", 1)),
            },
        )

    def get(self, object_id: str) -> dict[str, Any]:
        if object_id in self.recovery_errors:
            raise edit_files.recovery_error(object_id, self.recovery_errors[object_id]["files"])
        edit_files.check_available(self.records.db, object_id)
        record = self.records.find(OBJECT, object_id)
        if record is None or record.get("deleted"):
            raise ContractError("not_found", t("Research object {object_id} was not found.", object_id=object_id))
        return record

    def list(
        self,
        *,
        workspace_id: str | None = None,
        scope: str = "workspace",
        kind: str | None = None,
        folder: str | None = None,
        query: str | None = None,
    ) -> list[dict[str, Any]]:
        if kind is not None and kind not in OBJECT_KINDS:
            raise ContractError("invalid_input", t("Unsupported object kind: {kind}", kind=kind))
        items = [r for r in self.records.list(OBJECT) if not r.get("deleted")]
        if scope != "all" and workspace_id is not None:
            items = [r for r in items if r.get("workspaceId") == workspace_id]
        if kind is not None:
            items = [r for r in items if r.get("kind") == kind]
        if folder is not None:
            items = [r for r in items if r.get("folder") == folder]
        if query:
            needle = query.strip().lower()
            items = [r for r in items if needle in str(r.get("name", "")).lower()]
        return items

    def list_folders(self, *, kind: str | None = None) -> list[dict[str, Any]]:
        rows = [f for f in self.records.list(FOLDER) if not f.get("deleted")]
        if kind is not None:
            rows = [f for f in rows if f.get("kind") == kind]
        return sorted(rows, key=lambda f: (f.get("kind", ""), f.get("name", "").casefold()))

    def _ensure_folder(self, kind: str, folder_name: str | None) -> None:
        if not folder_name:
            return
        fid = f"{kind}:{folder_name}"
        existing = self.records.find(FOLDER, fid)
        if existing is None or existing.get("deleted"):
            now = int(time.time() * 1000)
            self.records.put(
                FOLDER,
                {"id": fid, "kind": kind, "name": folder_name, "createdAt": now, "deleted": False},
            )

    def bindings(self, record):
        adapter = self.registry.get(record["kind"])
        bindings = adapter.extract_refs(record["settings"])
        if record["kind"] != "notebook" and record.get("directory"):
            picks, _ = pick_bindings(record["directory"], record["entry"], record["settings"], self.references)
            bindings.extend(picks)
        return bindings

    def _sync_refs(self, record: dict[str, Any]) -> list[dict[str, Any]]:
        if self.library is None:
            return []
        bindings = self.bindings(record)
        return self.library.store.sync_owner_refs(
            owner_id=record["id"],
            workspace_id=record["workspaceId"],
            owner_kind=record["kind"],
            owner_name=record["name"],
            bindings=bindings,
        )

    def create(
        self,
        args: dict[str, Any],
        *,
        workspace_id: str,
        extra_files: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        if args.get("writeAsCode") and not args.get("copyOf"):
            raise ContractError("invalid_input", t("Select an object to convert as a copy."))
        kind = args.get("kind")
        adapter = self.registry.get(kind)

        # Single-track hard constraint (contracts.md #3): fromRun is ONLY allowed for notebook review.
        if args.get("fromRun") is not None and kind != "notebook":
            raise ContractError(
                "invalid_input",
                t("fromRun is only supported when creating a notebook; publish a snapshot and pass fromVersion for downstream research objects."),
            )

        if args.get("fromVersion") and self.library is not None:
            ver = self.library.store.get_version(args["fromVersion"])
            if ver is None:
                raise ContractError(
                    "not_found",
                    t("Snapshot version {version_id} was not found.", version_id=args["fromVersion"]),
                )
            item = self.library.store.get_item(item_id=ver["itemId"])
            ver_kind = item["kind"] if item else None
            ver_settings = (ver.get("meta") or {}).get("settings") or {}
            ver_data = dict(ver_settings.get("data") or {})
            inherited_data: dict[str, Any] = {}
            for key in ("symbols", "list", "listId", "index", "timeframe", "since", "start", "until", "end"):
                if ver_data.get(key):
                    inherited_data[key] = ver_data[key]
            if ver_kind == "allocation" and not any(inherited_data.get(k) for k in ("symbols", "list", "listId", "index")):
                pool = (ver_settings.get("params") or {}).get("pool") or []
                market_syms = [
                    r.get("instrumentId") or r.get("ticker")
                    for r in pool
                    if isinstance(r, dict) and not r.get("versionId") and not r.get("strategyObjectId") and (r.get("instrumentId") or r.get("ticker"))
                ]
                if market_syms:
                    inherited_data["symbols"] = market_syms
            args = {**args, "_fromVersionKind": ver_kind, "_fromVersionData": inherited_data}

        preset = None
        if args.get("preset"):
            preset = adapter.preset_by_id(args["preset"])
            if preset is None:
                raise ContractError("not_found", t("Preset '{preset}' was not found for {kind}.", preset=args["preset"], kind=kind))

        if args.get("fromNotebook") and any(args.get(key) is not None for key in (
            "copyOf", "preset", "fromRun", "fromVersion", "mode", "formula", "code", "universeCode", "libraryInputs", "data",
        )):
            raise ContractError("invalid_input", t("Use the inputs and code from the notebook preview."))
        not_taken: list[str] = []
        if args.get("copyOf"):
            source = self.get(args["copyOf"])
            if (source["kind"] == "notebook" and source["settings"].get("fromRun")
                    and source["workspaceId"] != workspace_id):
                raise ContractError("conflict", t("Create the review in the run's workspace."))
            if source["kind"] != kind:
                raise ContractError("invalid_input", t("copyOf object has kind {src}, not {dst}.", src=source["kind"], dst=kind))
            defaults = {
                "mode": source.get("mode"),
                "entry": source.get("entry") or adapter.default_entry,
                "settings": dict(source.get("settings") or {}),
                "files": {},
            }
            if args.get("writeAsCode"):
                defaults.update(adapter.convert_to_code(source))
            copy_dir = Path(source["directory"])
            if not copy_dir.is_dir():
                raise ContractError("not_found", t("The project directory is unavailable."))
        else:
            copy_dir = None
            from_nb = args.get("fromNotebook")
            if isinstance(from_nb, dict) and from_nb.get("objectId"):
                nb = self.get(from_nb["objectId"])
                if nb["kind"] != "notebook":
                    raise ContractError("invalid_input", t("fromNotebook.objectId must reference a notebook."))
                nb_adapter = self.registry.get("notebook")
                lib_store = self.library.store if self.library is not None else None
                extracted = nb_adapter.extract_for_create(
                    nb,
                    target_kind=kind,
                    cells=from_nb.get("cells"),
                    library_store=lib_store,
                )
                from .notebook_file import check_baseline

                check_baseline(from_nb, {"version": extracted["expectedVersion"],
                                         "projectDigest": extracted["expectedProjectDigest"]})
                if from_nb.get("previewDigest") != extracted["previewDigest"]:
                    raise ContractError("conflict", t("The notebook inputs changed. Preview the extraction again."))
                if not extracted["valid"]:
                    raise ContractError("invalid_input", t("Resolve the notebook extraction issues first."),
                                        {"issues": extracted["conflicts"]})
                not_taken = extracted["notTaken"]
                args = {**args, **extracted["createPayload"]}
            defaults = adapter.create_defaults(args, preset=preset)

        obj_id = f"{kind[:3]}_{uuid4().hex[:14]}"
        folder_name = _clean_folder(args.get("folder"))
        name = _clean_name(args.get("name") or (preset["name"] if preset else None), adapter.default_name)
        directory = self.root / obj_id
        directory.mkdir(parents=True)
        try:
            if copy_dir is not None:
                changes.copy_project(copy_dir, directory)
            if extra_files:
                files_map = dict(extra_files)
                if args.get("universeCode") is not None:
                    files_map[code_universe.ENTRY] = args["universeCode"]
                defaults["files"] = files_map
                if args.get("entry") and isinstance(args["entry"], str):
                    defaults["entry"] = args["entry"]
            elif args.get("universeCode") is not None:
                defaults["files"][code_universe.ENTRY] = args["universeCode"]
            for rel, content in (defaults.get("files") or {}).items():
                target = edit_files.file_path(directory, rel)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content.encode("utf-8"))

            now = int(time.time() * 1000)
            record = {
                "id": obj_id,
                "kind": kind,
                "name": name,
                "folder": folder_name,
                "mode": defaults.get("mode"),
                "entry": defaults.get("entry") or adapter.default_entry,
                "workspaceId": workspace_id,
                "directory": str(directory),
                "settings": defaults.get("settings") or {},
                "version": 1,
                "developer": None,
                "createdAt": now,
                "updatedAt": now,
                "deleted": False,
            }
            with self.records.edit(self.references):
                if copy_dir is not None:
                    if self.get(source["id"]) != source:
                        raise ContractError("conflict", t("The workspace changed during the copy."))
                if args.get("fromNotebook"):
                    check_baseline(from_nb, {"version": self.get(nb["id"])["version"],
                                             "projectDigest": edit_files.project_digest(nb)})
                self.check_bindings(record)
                self._ensure_folder(kind, folder_name)
                saved = self.records.put(OBJECT, record)
                refs = self._sync_refs(saved)
        finally:
            if self.records.find(OBJECT, obj_id) is None:
                shutil.rmtree(directory)
        self.publish(saved)
        return {**saved, "refs": refs, **({"notTaken": not_taken} if args.get("fromNotebook") else {})}

    def check_bindings(self, record, *, restoring=False):
        if self.references is None:
            return
        if record["kind"] == "notebook" and record["settings"].get("fromRun"):
            run = self.records.find(RUN, record["settings"]["fromRun"]["runId"])
            if not run or run.get("deleted") or run["workspaceId"] != record["workspaceId"]:
                raise ContractError("conflict", t("The original run for this review notebook is missing."))
        if record["kind"] == "allocation":
            pool = (record.get("settings") or {}).get("params", {}).get("pool") or []
            for row in pool:
                if isinstance(row, dict) and row.get("strategyObjectId") and not row.get("versionId"):
                    soid = str(row["strategyObjectId"])
                    target_obj = self.records.find(OBJECT, soid)
                    if (
                        target_obj is None
                        or target_obj.get("deleted")
                        or target_obj.get("kind") != "strategy"
                        or target_obj.get("workspaceId") != record["workspaceId"]
                    ):
                        raise ContractError(
                            "conflict" if restoring else "not_found",
                            t("Referenced workspace strategy '{object_id}' was not found.", object_id=soid),
                        )
                    row.setdefault("name", target_obj["name"])
                    row.setdefault("ticker", soid)
                    row.setdefault("group", "Strategies")
        bindings = self.bindings(record)
        missing = self.references.missing_versions([vid for vid, _ in bindings])
        if missing:
            raise ContractError(
                "conflict" if restoring else "not_found",
                t("Referenced snapshot version(s) do not exist: {ids}", ids=", ".join(missing)),
                {"missingVersionIds": missing},
            )

        for version_id, binding in bindings:
            if binding.startswith("pick:"):
                continue
            if binding.startswith("pool:"):
                item, version = self.references.require_kind(version_id, {"strategy_returns"})
                row = record["settings"]["params"]["pool"][int(binding.split(":")[1])]
                row.update({key: version[key] for key in ("currency", "calendarId", "netOfCost", "version")})
                row.update(name=item["name"], kind=item["kind"])
            elif record["kind"] in ("strategy", "signal"):
                expected = {"signal", "allocation"} if record["kind"] == "strategy" else {"signal"}
                self.references.require_kind(version_id, expected)

    @staticmethod
    def _universe_selector_changed(prev_data: dict[str, Any], next_data: dict[str, Any]) -> bool:
        def _sig(d: dict[str, Any]) -> tuple[Any, ...]:
            syms = d.get("symbols") or []
            norm_syms = tuple(
                (item.get("instrument", {}).get("instrumentId") or item.get("instrumentId") or item.get("symbol") or str(item))
                if isinstance(item, dict) else str(item)
                for item in syms
            ) if isinstance(syms, list) else ()
            idx = d.get("index")
            idx_sig = (
                (idx.get("symbol") or (idx.get("instrument") or {}).get("instrumentId") or (idx.get("instrument") or {}).get("symbol"))
                if isinstance(idx, dict) else None
            )
            return (
                d.get("universe"),
                d.get("list") or d.get("listId"),
                idx_sig,
                norm_syms,
            )

        return _sig(prev_data) != _sig(next_data)

    @staticmethod
    def _classify_market_items(items: list[Any]) -> list[str]:
        from ..native import capabilities as CAP

        inferred: list[str] = []
        for item in items:
            if isinstance(item, dict) and isinstance(item.get("instrument"), dict):
                rec = item["instrument"]
            elif isinstance(item, dict):
                rec = item
            else:
                rec = {"symbol": str(item)}
            try:
                cap = CAP.classify_instrument(rec)
                if cap.market and cap.market != "OTHER" and cap.market not in inferred:
                    inferred.append(cap.market)
            except (KeyError, TypeError, ValueError):
                continue
        return inferred

    @staticmethod
    def _infer_index_market(idx: dict[str, Any]) -> list[str]:
        from ..native import capabilities as CAP

        inst = idx.get("instrument") if isinstance(idx.get("instrument"), dict) else idx
        venue = str(inst.get("venueId") or inst.get("venue") or "").strip().upper()
        sym = str(inst.get("symbol") or inst.get("displaySymbol") or "").strip().upper()
        if venue in CAP.CN_VENUES or sym.startswith("CN:") or sym.endswith((".SH", ".SS", ".SZ", ".BJ")) or any(
            code in sym for code in ("000300", "000905", "000016", "399")
        ):
            return ["CN"]
        if venue in CAP.HK_VENUES or sym.startswith("HK:") or sym.endswith(".HK") or sym in ("^HSI", "^HSCE", "^HSTECH"):
            return ["HK"]
        if venue in CAP.TW_VENUES or sym.startswith("TW:") or sym.endswith((".TW", ".TWO")) or sym in ("^TWII", "^TPEX"):
            return ["TW"]
        return ["US"]

    def _infer_strategy_markets_from_data(self, data: dict[str, Any]) -> list[str]:
        scope = data.get("candidates") if data.get("universe") == "code" and isinstance(data.get("candidates"), dict) else data
        syms = scope.get("symbols")
        if isinstance(syms, list) and syms:
            return self._classify_market_items(syms)

        list_id = scope.get("list") or scope.get("listId")
        if isinstance(list_id, str) and list_id.strip():
            rec = self.records.find("qlist", list_id.strip())
            members = rec.get("members") if isinstance(rec, dict) and not rec.get("deleted") else None
            if isinstance(members, list) and members:
                return self._classify_market_items(members)

        idx = scope.get("index")
        if isinstance(idx, dict) and idx:
            return self._infer_index_market(idx)
        return []

    def baseline(self, object_id, args):
        current = self.get(object_id)
        expected = args.get("expectedVersion")
        if expected is not None and expected != current["version"]:
            raise ContractError(
                "conflict",
                t("Object changed concurrently (expected version {expected}, actual {actual}).",
                  expected=expected, actual=current["version"]),
                {"version": current["version"]},
            )
        return current

    def prepare_update(self, object_id, args):
        current = self.baseline(object_id, args)
        adapter = self.registry.get(current["kind"])
        before_settings = dict(current.get("settings") or {})
        next_settings = dict(before_settings)
        next_mode = current.get("mode")
        next_entry = current.get("entry")
        converted_files: dict[str, str] = {}

        if args.get("writeAsCode"):
            if any(key in args for key in ("mode", "code", "formula", "data", "run", "params", "libraryInputs")):
                raise ContractError("invalid_input", t("Save settings before converting to code."))
            converted = adapter.convert_to_code(current)
            next_mode = converted.get("mode", next_mode)
            if converted.get("entry"):
                next_entry = converted["entry"]
            next_settings = dict(converted.get("settings") or next_settings)
            converted_files = dict(converted.get("files") or {})

        if "mode" in args and args["mode"] is not None:
            next_mode = adapter.validate_mode(args["mode"])
            next_settings = adapter.switch_mode(next_settings, next_mode)
        if "formula" in args:
            next_settings["formula"] = args["formula"]
        for section in ("data", "params", "run", "libraryInputs"):
            if section in args:
                if args[section] is None:
                    next_settings.pop(section, None)
                elif section == "data" and isinstance(args[section], dict):
                    cur_data = next_settings.get("data") if isinstance(next_settings.get("data"), dict) else {}
                    next_settings["data"] = _merge_data_settings(cur_data, args[section])
                    if "freezeId" not in args[section]:
                        next_settings.pop("freezeId", None)
                elif section == "run" and current["kind"] == "strategy" and isinstance(args[section], dict) and isinstance(next_settings.get(section), dict):
                    next_settings[section] = _merge_run_settings(next_settings[section], args[section])
                elif isinstance(args[section], dict) and isinstance(next_settings.get(section), dict):
                    next_settings[section] = _merge_settings(next_settings[section], args[section])
                else:
                    next_settings[section] = args[section]

        if current["kind"] == "strategy":
            from ..native import capabilities as CAP
            from . import strategy_settings as SS

            prev_run = dict(before_settings.get("run") or {})
            next_run = dict(next_settings.get("run") or {})
            if "data" in args and isinstance(next_settings.get("data"), dict):
                next_data = next_settings["data"]
                prev_data = before_settings.get("data") if isinstance(before_settings.get("data"), dict) else {}
                inferred_markets = self._infer_strategy_markets_from_data(next_data)
                if inferred_markets:
                    pruned_run, _ = CAP.prune_run_settings_for_markets(
                        next_run,
                        inferred_markets,
                        primary_timeframe=next_data.get("timeframe"),
                        drop_empty_sections=True,
                    )
                    next_run = pruned_run
                    # Prune ONLY crypto-perp-only extras when switching to a non-perp universe; preserve shares/st/industry/derived_value/etc.
                    if "CRYPTO_PERP" not in inferred_markets and isinstance(next_data.get("extras"), list):
                        if "extras" not in (args.get("data") or {}):
                            kept_extras = [x for x in next_data["extras"] if x not in _PERP_ONLY_EXTRAS]
                            if kept_extras:
                                next_data["extras"] = kept_extras
                            else:
                                next_data.pop("extras", None)
                elif next_data.get("timeframe"):
                    pruned_run, _ = CAP.prune_run_settings_for_markets(
                        next_run,
                        (),
                        primary_timeframe=next_data.get("timeframe"),
                    )
                    next_run = pruned_run
                if self._universe_selector_changed(prev_data, next_data):
                    incoming_data = args.get("data") if isinstance(args.get("data"), dict) else {}
                    for stale_key in ("source", "depthConflictResolution", "autoFillTicks", "replaceSource"):
                        if stale_key not in incoming_data:
                            next_data.pop(stale_key, None)
            if (
                isinstance(args.get("run"), dict)
                and isinstance(args["run"].get("exchange"), dict)
                and "leverage" in args["run"]["exchange"]
                and "maxPosition" not in args["run"]
            ):
                next_run = SS.sync_max_position_with_leverage(prev_run, next_run)
            if "run" in next_settings or next_run or ("data" in args and "run" in before_settings):
                next_settings["run"] = next_run
            _clear_freeze_on_stream_mode_change(args, prev_run, next_run, next_settings)

        validated_settings = adapter.validate_settings(next_settings, mode=next_mode)
        next_name = _clean_name(args["name"], current["name"]) if args.get("name") is not None else current["name"]
        next_folder = _clean_folder(args["folder"]) if "folder" in args else current.get("folder")

        files = converted_files
        if next_mode == "code" and current["mode"] != next_mode and not converted_files and args.get("code") is None:
            for rel, content in adapter.seed_code_files({**current, "settings": validated_settings}).items():
                if not edit_files.file_path(Path(current["directory"]), rel).exists():
                    files[rel] = content
        if args.get("code") is not None:
            if current["kind"] == "notebook":
                from . import notebook_file

                notebook_file.check_baseline(args, {"version": current["version"],
                                                    "projectDigest": edit_files.project_digest(current)})
                notebook_file.parse(args["code"])
            files[next_entry] = args["code"]
        if args.get("universeCode") is not None:
            files[code_universe.ENTRY] = args["universeCode"]
        updated = {**current, "name": next_name, "folder": next_folder, "mode": next_mode,
                   "entry": next_entry, "settings": validated_settings}
        return current, updated, {path: text.encode() for path, text in files.items()}

    def save_record(self, previous, updated):
        current = self.get(previous["id"])
        if current != previous:
            raise ContractError("conflict", t("This object was edited in another window."),
                                {"version": current["version"]})
        self._ensure_folder(current["kind"], updated["folder"])
        saved = self.records.put(OBJECT, {**updated, "version": current["version"] + 1})
        return {**saved, "refs": self._sync_refs(saved)}

    def commit(self, previous, updated, edit=None):
        with self.records.edit(self.references) as db:
            if edit is not None:
                edit.finish(db, self.references)
                changes.remember_files(db, previous, edit.files)
            saved = self.save_record(previous, updated)
        self.publish(saved)
        keys = ("name", "folder", "mode", "entry", "settings")
        return {**saved, "changed": _diff_dict({k: previous[k] for k in keys}, {k: saved[k] for k in keys})}

    async def save(self, previous, updated, files, args):
        self.check_bindings(updated)
        if not files:
            return self.commit(previous, updated)
        overwrite = not args.get("writeAsCode")
        expected = args.get("expectedProjectDigest")
        edit = edit_files.ProjectEdit(self.records, previous, files, expected=expected, overwrite=overwrite)
        if not expected and any(old is not None and old != data for old, data in edit.files.values()):
            raise ContractError("conflict", t("Read the current project digest before replacing files."))
        return await edit.commit(self, updated, lambda change: self.commit(previous, updated, change))

    def update(self, object_id: str, args: dict[str, Any]) -> dict[str, Any]:
        """Synchronous updates may only seed missing files, never overwrite a buffer."""
        previous, updated, files = self.prepare_update(object_id, args)
        self.check_bindings(updated)
        if not files:
            return self.commit(previous, updated)
        edit = edit_files.ProjectEdit(self.records, previous, files, expected=args.get("expectedProjectDigest"))
        edit.begin()
        try:
            edit.apply_local()
            return self.commit(previous, updated, edit)
        finally:
            edit_files.recover_local(self.records, object_id)

    def has_active_runs(self, object_id: str) -> bool:
        workspace_id = self.records.get(OBJECT, object_id)["workspaceId"]
        for run in self.records.list(RUN):
            if (not run.get("deleted") and run.get("objectId") == object_id
                    and run["workspaceId"] == workspace_id and run.get("state") in ACTIVE):
                return True
        return False

    def _finish_delete(self, object_id):
        staged = self.records.root / "removed-projects" / object_id
        if not staged.exists():
            return
        record = self.records.get(OBJECT, object_id)
        if record["deleted"]:
            shutil.rmtree(staged)
        else:
            staged.rename(self.root / object_id)

    def delete(self, object_id: str, *, call=None, expected=None) -> dict[str, Any]:
        staged = self.records.root / "removed-projects" / object_id
        moved = False
        try:
            with self.records.edit(self.references):
                record = self.get(object_id)
                if self.has_active_runs(object_id):
                    raise ContractError("busy", t("Cannot delete {name} while it has an active run.", name=record["name"]))
                if record["kind"] == "strategy":
                    referencing = [
                        obj["name"]
                        for obj in self.records.list(OBJECT)
                        if not obj.get("deleted")
                        and obj.get("kind") == "allocation"
                        and obj.get("workspaceId") == record["workspaceId"]
                        and any(
                            isinstance(r, dict) and r.get("strategyObjectId") == object_id and not r.get("versionId")
                            for r in ((obj.get("settings") or {}).get("params") or {}).get("pool") or []
                        )
                    ]
                    if referencing:
                        raise ContractError(
                            "conflict",
                            t(
                                "Cannot delete strategy '{name}' because it is referenced by Allocation object(s): {owners}.",
                                name=record["name"],
                                owners=", ".join(referencing[:10]),
                            ),
                            {"referencingObjects": referencing},
                        )
                if expected is not None and expected != record:
                    raise ContractError("conflict", t("The project changed before deletion."))
                refs = self.references.owner_refs(object_id) if self.references is not None else []
                changes.remember_object_delete(self.records, record, refs, call=call)
                if self.references is not None:
                    self.references.delete_owner_refs(object_id)
                deleted = self.records.put(OBJECT, {**record, "deleted": True, "version": record["version"] + 1})
                project = self.root / record["id"]
                if project.exists():
                    staged.parent.mkdir(exist_ok=True)
                    project.rename(staged)
                    moved = True
        finally:
            if moved:
                self._finish_delete(object_id)
        self.publish(deleted)
        return {"objectId": object_id, "kind": record["kind"], "deleted": True}

    def manage_folders(self, args: dict[str, Any], *, workspace_id: str) -> dict[str, Any]:
        op = args["op"]
        kind = args["kind"]
        if kind not in OBJECT_KINDS:
            raise ContractError("invalid_input", t("Unsupported object kind: {kind}", kind=kind))
        name = _clean_folder(args.get("name"))
        if not name:
            raise ContractError("invalid_input", t("Folder name is required."))

        fid = f"{kind}:{name}"
        now = int(time.time() * 1000)

        if op == "create":
            existing = self.records.find(FOLDER, fid)
            if existing is not None and not existing.get("deleted"):
                raise ContractError("conflict", t("Folder '{name}' already exists.", name=name))
            saved = self.records.put(FOLDER, {"id": fid, "kind": kind, "name": name, "createdAt": now, "deleted": False})
            self.ctx.publish("object_changed", {"objectId": "", "kind": "folder", "workspaceId": workspace_id, "version": 0})
            return {"op": "create", "kind": kind, "name": saved["name"]}

        if op == "rename":
            old_name = _clean_folder(args.get("fromName"))
            if not old_name:
                raise ContractError("invalid_input", t("fromName is required for folder rename."))
            old_fid = f"{kind}:{old_name}"
            old_folder = self.records.find(FOLDER, old_fid)
            if old_folder is None or old_folder.get("deleted"):
                raise ContractError("not_found", t("Folder '{name}' does not exist.", name=old_name))
            if self.records.find(FOLDER, fid) is not None and not self.records.find(FOLDER, fid).get("deleted"):
                raise ContractError("conflict", t("Folder '{name}' already exists.", name=name))
            with self.records.edit(self.references) as db:
                self.records.put(FOLDER, {**old_folder, "deleted": True})
                self.records.put(FOLDER, {"id": fid, "kind": kind, "name": name, "createdAt": old_folder["createdAt"], "deleted": False})
                moved = 0
                for obj in self.records.list(OBJECT):
                    if not obj.get("deleted") and obj["kind"] == kind and obj.get("folder") == old_name:
                        edit_files.check_available(db, obj["id"])
                        self.save_record(obj, {**obj, "folder": name})
                        moved += 1
            self.ctx.publish("object_changed", {"objectId": "", "kind": "folder", "workspaceId": workspace_id, "version": 0})
            return {"op": "rename", "kind": kind, "fromName": old_name, "name": name, "movedObjects": moved}

        if op == "delete":
            existing = self.records.find(FOLDER, fid)
            if existing is None or existing.get("deleted"):
                raise ContractError("not_found", t("Folder '{name}' does not exist.", name=name))
            members = [
                obj["name"]
                for obj in self.records.list(OBJECT)
                if not obj.get("deleted") and obj.get("kind") == kind and obj.get("folder") == name
            ]
            if members:
                raise ContractError(
                    "conflict",
                    t("Folder '{name}' is not empty ({count} object(s)); move or delete them first.", name=name, count=len(members)),
                    {"objects": members[:20]},
                )
            self.records.put(FOLDER, {**existing, "deleted": True})
            self.ctx.publish("object_changed", {"objectId": "", "kind": "folder", "workspaceId": workspace_id, "version": 0})
            return {"op": "delete", "kind": kind, "name": name, "deleted": True}

        raise ContractError("invalid_input", t("manage_folders op must be create, rename, or delete."))

    def switch_library_refs(
        self,
        *,
        from_version_id: str,
        to_version_id: str,
        workspace_id: str,
        object_ids: list[str] | None = None,
        call=None,
    ) -> dict[str, Any]:
        """Switch downstream objects in ``workspace_id`` from ``from_version_id`` to ``to_version_id``."""
        if self.library is None:
            raise ContractError("unavailable", t("Snapshot library is not initialized."))
        saved = []
        with self.records.edit(self.references) as db:
            source = self.references.get_version(from_version_id)
            target = self.references.get_version(to_version_id)
            if source is None or target is None:
                raise ContractError("not_found", t("The selected snapshot version does not exist."))
            if source["itemId"] != target["itemId"] or from_version_id == to_version_id:
                raise ContractError("invalid_input", t("Select two different versions of the same snapshot."))
            owners = {obj["id"]: obj for obj in self.list(workspace_id=workspace_id)}
            targets = set(object_ids) if object_ids is not None else set(owners)
            if targets - owners.keys():
                raise ContractError("conflict", t("A selected object no longer belongs to this workspace."))
            plan = []
            for identity in sorted(targets):
                obj = owners[identity]
                adapter = self.registry.get(obj["kind"])
                owner_refs = [ref for ref in self.references.owner_refs(identity) if ref["versionId"] == from_version_id]
                bound = bool(owner_refs)
                settings, changed = adapter.rewrite_refs(obj["settings"], from_version_id, to_version_id)
                if any(ref["bindingKind"].startswith("pick:") for ref in owner_refs):
                    _, selected = pick_bindings(obj["directory"], obj["entry"], settings, self.references,
                                                switch=(from_version_id, to_version_id))
                    changed = changed or selected != settings
                    settings = selected
                if not changed and not bound and object_ids is None:
                    continue
                if not changed or not bound:
                    raise ContractError("conflict", t("The reference for {name} cannot be switched.", name=obj["name"]))
                edit_files.check_available(db, identity)
                updated = {**obj, "settings": adapter.validate_settings(settings, mode=obj["mode"])}
                self.check_bindings(updated)
                plan.append((obj, updated))
            for previous, updated in plan:
                saved.append(self.save_record(previous, updated))
        for obj in saved:
            self.publish(obj)
        return {"op": "switch_refs", "fromVersionId": from_version_id, "toVersionId": to_version_id,
                "switchedCount": len(saved), "objectIds": [obj["id"] for obj in saved]}
