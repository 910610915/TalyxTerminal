"""Market saved screens: workspace-isolated persistence, script files under ``userDir/screens/<id>.py``,
migration from Chart, and CRUD actions.

Python screen scripts live at ``Path(directories["userDir"]) / "screens/<id>.py"``. Metadata is extracted
from a top-level literal assignment ``SCREEN = {"lookback_days": ..., "fields": [...], "adjusted": True}``
via ``ast.literal_eval`` without executing any user code.
"""

from __future__ import annotations

import ast
import io
import tokenize
import uuid
from pathlib import Path
from typing import Any

from talyx_sdk.atomic import write_atomic
from talyx_sdk.errors import ContractError
from talyx_sdk.i18n import t

from .public_identity import fits, offset
from .screener_formula import conditions_to_formula
from .workspace_store import WorkspaceStore, now_ms

DEFAULT_SCRIPT_META = {
    "lookback_days": 260,
    "fields": ["open", "high", "low", "close", "volume"],
    "adjusted": True,
}

LEGACY_FIELD_RENAMES: dict[str, str] = {
    "rev_yoy": "revenue_yoy",
    "net_yoy": "net_income_yoy",
    "debt_ratio": "debt_to_assets",
    "div_yield": "dividend_yield",
    "gross_margin": "gross_margin_ttm",
    "net_margin": "net_margin_ttm",
    "revenue": "revenue_ttm",
    "net_income": "net_income_ttm",
    "roe": "roe_ttm",
    "eps": "eps_ttm",
}
LEGACY_PCT_FIELDS: frozenset[str] = frozenset({
    "roe",
    "gross_margin",
    "net_margin",
    "debt_ratio",
    "rev_yoy",
    "net_yoy",
})

_VALID_SCOPE_POOLS = frozenset({"limit_up", "broken", "limit_down", "yesterday_limit_up", "margin"})
_VALID_SCOPE_MARKET_TYPES = frozenset({"spot", "swap", "perpetual", "perp", "future", "futures", "option"})


def _divide_pct_value(raw: Any) -> Any:
    if isinstance(raw, bool) or raw is None:
        return raw
    if isinstance(raw, list):
        return [_divide_pct_value(item) for item in raw]
    if isinstance(raw, tuple):
        return [_divide_pct_value(item) for item in raw]
    if isinstance(raw, (int, float)):
        return round(float(raw) / 100.0, 10)
    if isinstance(raw, str):
        text = raw.strip()
        try:
            return round(float(text) / 100.0, 10)
        except ValueError:
            return raw
    return raw


def _rewrite_formula_tokens(expr: str) -> tuple[str, bool, bool]:
    """Rename standalone legacy financial identifiers in a formula without touching string literals.

    Returns ``(rewritten_expr, renamed_any, touched_pct_field)``.
    """
    if not expr or not expr.strip():
        return expr, False, False
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(expr).readline))
    except (tokenize.TokenError, IndentationError):
        return expr, False, False
    out_parts: list[str] = []
    last_end = (1, 0)
    prev_tok_str = ""
    renamed_any = False
    touched_pct = False
    lines = expr.splitlines(keepends=True)

    def _slice_between(start_pos: tuple[int, int], end_pos: tuple[int, int]) -> str:
        s_line, s_col = start_pos
        e_line, e_col = end_pos
        if s_line == e_line:
            return lines[s_line - 1][s_col:e_col] if s_line - 1 < len(lines) else ""
        chunks: list[str] = []
        if s_line - 1 < len(lines):
            chunks.append(lines[s_line - 1][s_col:])
        for ln in range(s_line + 1, e_line):
            if ln - 1 < len(lines):
                chunks.append(lines[ln - 1])
        if e_line - 1 < len(lines):
            chunks.append(lines[e_line - 1][:e_col])
        return "".join(chunks)

    for tok in tokens:
        if tok.type in (tokenize.ENDMARKER, tokenize.NEWLINE, tokenize.NL):
            continue
        out_parts.append(_slice_between(last_end, tok.start))
        tok_str = tok.string
        if tok.type == tokenize.NAME and prev_tok_str != "." and tok_str in LEGACY_FIELD_RENAMES:
            if tok_str in LEGACY_PCT_FIELDS:
                touched_pct = True
            tok_str = LEGACY_FIELD_RENAMES[tok_str]
            renamed_any = True
        out_parts.append(tok_str)
        last_end = tok.end
        prev_tok_str = tok.string
    if lines:
        out_parts.append(_slice_between(last_end, (len(lines), len(lines[-1]))))
    return "".join(out_parts), renamed_any, touched_pct


def _script_references_legacy_financials(source: str | None) -> bool:
    """Detect legacy renamed financial field names in a user Python screen script without executing it."""
    if not source or not source.strip():
        return False
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    except (tokenize.TokenError, IndentationError):
        return False
    prev_str = ""
    for tok in tokens:
        if tok.type == tokenize.NAME and prev_str == "." and tok.string in LEGACY_FIELD_RENAMES:
            return True
        if tok.type == tokenize.STRING:
            unquoted = tok.string.strip("\"'")
            if unquoted in LEGACY_FIELD_RENAMES:
                return True
        prev_str = tok.string
    return False


def migrate_legacy_screen_record(record: dict[str, Any]) -> dict[str, Any]:
    """Migrate legacy saved user screens on read: rename old financial fields, convert structured
    condition percentage thresholds (e.g. ``roe > 15`` -> ``roe_ttm > 0.15``), and attach a
    migration note when freeform formulas or Python screen scripts reference legacy fields."""
    already = bool(record.get("financialsMigrated"))
    out = {k: v for k, v in record.items() if k != "financialsMigrated"}
    if already:
        return out

    migrated_structured = False
    touched_freeform_pct = False
    touched_script_legacy = False
    conds = out.get("conditions")
    if isinstance(conds, list):
        new_conds: list[dict[str, Any]] = []
        for raw_cond in conds:
            if not isinstance(raw_cond, dict):
                new_conds.append(raw_cond)
                continue
            cond = dict(raw_cond)
            op = str(cond.get("op") or "").strip().lower()
            if op == "expr":
                expr_val = str(cond.get("field") or "")
                rewritten, changed, has_pct = _rewrite_formula_tokens(expr_val)
                if changed:
                    cond["field"] = rewritten
                    migrated_structured = True
                if has_pct:
                    touched_freeform_pct = True
            else:
                raw_field = str(cond.get("field") or "").strip()
                if raw_field in LEGACY_FIELD_RENAMES:
                    cond["field"] = LEGACY_FIELD_RENAMES[raw_field]
                    migrated_structured = True
                    if raw_field in LEGACY_PCT_FIELDS:
                        for key in ("rhs", "lo", "hi"):
                            if key in cond and cond[key] is not None:
                                cond[key] = _divide_pct_value(cond[key])
            new_conds.append(cond)
        out["conditions"] = new_conds

    formula = out.get("formula")
    if isinstance(formula, str) and formula.strip():
        if out.get("mode") == "conditions" and migrated_structured and isinstance(out.get("conditions"), list):
            try:
                out["formula"] = conditions_to_formula(out["conditions"])
            except ContractError:
                rewritten, _changed, has_pct = _rewrite_formula_tokens(formula)
                out["formula"] = rewritten
                touched_freeform_pct = touched_freeform_pct or has_pct
        else:
            rewritten, changed, has_pct = _rewrite_formula_tokens(formula)
            if changed:
                out["formula"] = rewritten
            if has_pct:
                touched_freeform_pct = True

    if out.get("mode") == "script":
        script_meta = out.get("scriptMeta")
        meta_fields = script_meta.get("fields") if isinstance(script_meta, dict) else None
        has_legacy_meta_field = isinstance(meta_fields, list) and any(
            isinstance(f, str) and f in LEGACY_FIELD_RENAMES for f in meta_fields
        )
        if has_legacy_meta_field or _script_references_legacy_financials(out.get("script")):
            touched_script_legacy = True

    sort_by = out.get("sortBy")
    if isinstance(sort_by, str) and sort_by in LEGACY_FIELD_RENAMES:
        out["sortBy"] = LEGACY_FIELD_RENAMES[sort_by]
    cols = out.get("columns")
    if isinstance(cols, list):
        out["columns"] = [LEGACY_FIELD_RENAMES.get(c, c) if isinstance(c, str) else c for c in cols]

    if touched_script_legacy and not out.get("migrationNote"):
        out["migrationNote"] = t(
            "Legacy financial field names in this script were renamed and now use decimal units (e.g. roe_ttm with 0.15 for 15%). Please review and save the updated script."
        )
    elif touched_freeform_pct and not out.get("migrationNote"):
        out["migrationNote"] = t(
            "Financial ratio and growth fields were renamed and now use decimal units (e.g. 0.15 for 15%). Please review thresholds in this formula."
        )
    return out


def _validate_screen_header(value: Any, meta: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ContractError("invalid_input", t("SCREEN header must be a dict"))
    lookback = value.get("lookback_days", meta["lookback_days"])
    if not isinstance(lookback, int) or isinstance(lookback, bool) or lookback < 0 or lookback > 5000:
        raise ContractError("invalid_input", t("SCREEN.lookback_days must be an integer 0..5000"))
    fields = value.get("fields", meta["fields"])
    if not isinstance(fields, list) or not all(isinstance(f, str) for f in fields):
        raise ContractError("invalid_input", t("SCREEN.fields must be a list of strings"))
    adjusted = value.get("adjusted", meta["adjusted"])
    if not isinstance(adjusted, bool):
        raise ContractError("invalid_input", t("SCREEN.adjusted must be a boolean"))
    out: dict[str, Any] = {
        "lookback_days": lookback,
        "fields": list(fields),
        "adjusted": adjusted,
    }
    if "timeframe" in value:
        if not isinstance(value["timeframe"], str):
            raise ContractError("invalid_input", t("SCREEN.timeframe must be a string"))
        out["timeframe"] = value["timeframe"]
    return out


def parse_script_header(source: str) -> dict[str, Any]:
    """Extract top-level literal ``SCREEN = {...}`` using ``ast.literal_eval`` without executing code."""
    meta = dict(DEFAULT_SCRIPT_META)
    if not source or not source.strip():
        return meta
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        raise ContractError("invalid_input", t("Screen script has a syntax error on line {line}: {msg}",
                                               line=exc.lineno or 1, msg=exc.msg or str(exc))) from exc
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "SCREEN":
                    try:
                        value = ast.literal_eval(node.value)
                    except (ValueError, SyntaxError, TypeError) as exc:
                        raise ContractError("invalid_input",
                                            t("SCREEN header must be a static literal dict")) from exc
                    return _validate_screen_header(value, meta)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == "SCREEN":
            if node.value is not None:
                try:
                    value = ast.literal_eval(node.value)
                except (ValueError, SyntaxError, TypeError) as exc:
                    raise ContractError("invalid_input", t("SCREEN header must be a static literal dict")) from exc
                return _validate_screen_header(value, meta)
    return meta


def screen_summary(screen: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": screen["id"],
        "name": screen["name"],
        "revision": screen["revision"],
        "mode": screen["mode"],
        "scope": screen["scope"],
        "timeframe": screen["timeframe"],
        "formula": screen.get("formula"),
        "sortBy": screen.get("sortBy"),
        "sortDir": screen.get("sortDir"),
        "groupBy": screen.get("groupBy"),
        "columns": screen.get("columns"),
        "scriptPath": screen.get("scriptPath"),
        "scriptMeta": screen.get("scriptMeta"),
        "draftNote": screen.get("draftNote"),
        "migrationNote": screen.get("migrationNote"),
        "updatedAt": screen.get("updatedAt"),
    }


class Screens:
    def __init__(self, market, store: WorkspaceStore, user_dir: Path | None = None):
        self.market = market
        self.store = store
        base_root = getattr(market, "root", None)
        self.user_dir = Path(user_dir) if user_dir is not None else ((Path(base_root) / "user") if base_root is not None else (Path(store.path).parent / "user"))
        self.screens_dir = self.user_dir / "screens"

    def set_user_dir(self, user_dir: Path) -> None:
        self.user_dir = Path(user_dir)
        self.screens_dir = self.user_dir / "screens"

    def script_file(self, screen_id: str) -> Path:
        if not isinstance(screen_id, str) or ".." in screen_id or "/" in screen_id or "\\" in screen_id:
            raise ContractError("invalid_input", t("Invalid screen id {screen_id}", screen_id=screen_id))
        safe = "".join(ch for ch in screen_id if ch.isalnum() or ch in ("-", "_"))
        if not safe or safe != screen_id:
            raise ContractError("invalid_input", t("Invalid screen id {screen_id}", screen_id=screen_id))
        base = self.screens_dir.resolve()
        candidate = (base / f"{safe}.py").resolve()
        if not candidate.is_relative_to(base):
            raise ContractError("invalid_input", t("Invalid screen id {screen_id}", screen_id=screen_id))
        return candidate

    def _write_script_file(self, screen_id: str, source: str) -> str:
        path = self.script_file(screen_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(path, source.encode("utf-8"))
        return f"screens/{path.name}"

    def _delete_script_file(self, screen_id: str) -> None:
        path = self.script_file(screen_id)
        if path.is_file():
            path.unlink(missing_ok=True)

    def _hydrate(self, record: dict[str, Any]) -> dict[str, Any]:
        """Attach script source & parsed SCREEN metadata and migrate legacy financial fields on read."""
        out = dict(record)
        if out.get("mode") == "script":
            path = self.script_file(out["id"])
            if path.is_file():
                source = path.read_text(encoding="utf-8")
                out["script"] = source
                out["scriptPath"] = f"screens/{path.name}"
                if not out.get("scriptMeta"):
                    try:
                        out["scriptMeta"] = parse_script_header(source)
                    except ContractError:
                        out["scriptMeta"] = dict(DEFAULT_SCRIPT_META)
            elif out.get("script"):
                # Migrate legacy inline SQLite script lazily onto disk.
                rel = self._write_script_file(out["id"], out["script"])
                out["scriptPath"] = rel
                if not out.get("scriptMeta"):
                    try:
                        out["scriptMeta"] = parse_script_header(out["script"])
                    except ContractError:
                        out["scriptMeta"] = dict(DEFAULT_SCRIPT_META)
        return migrate_legacy_screen_record(out)

    def all(self, workspace: str) -> list[dict[str, Any]]:
        return [self._hydrate(item) for item in self.store.list_screens(workspace)]

    def get(self, workspace: str, screen_id: str) -> dict[str, Any]:
        found = self.store.get_screen(workspace, screen_id)
        if found is None:
            raise ContractError("not_found", t("No screen {screen_id} in this workspace", screen_id=screen_id))
        return self._hydrate(found)

    def save(self, workspace: str, screen_id: str | None, revision: int | None, spec: dict[str, Any], *,
             call=None) -> dict[str, Any]:
        name = (spec.get("name") or "").strip()
        if not name or len(name) > 120:
            raise ContractError("invalid_input", t("Screen name must be 1 to 120 characters"))
        scope = dict(spec.get("scope") or {})
        if scope.get("kind") == "watchlist" and scope.get("watchlistId"):
            wl = self.market.watchlists.get(scope["watchlistId"])
            scope["watchlistId"] = wl["id"]
            spec = {**spec, "scope": scope}
        now = now_ms()
        if screen_id is None:
            new_id = "sc-" + uuid.uuid4().hex[:12]
            record = {
                **spec,
                "id": new_id,
                "name": name,
                "revision": 1,
                "updatedAt": now,
            }
        else:
            current = self.get(workspace, screen_id)
            if revision != current["revision"]:
                raise ContractError("conflict", t("The screen changed meanwhile"), {"revision": current["revision"]})
            record = {
                **current,
                **spec,
                "id": current["id"],
                "name": name,
                "revision": revision + 1,
                "updatedAt": now,
            }
        # User explicitly saved the screen: clear any transient legacy migration banner.
        record.pop("migrationNote", None)
        script_source: str | None = None
        if record.get("mode") == "script":
            script_source = str(record.get("script") or "")
            if not script_source.strip():
                raise ContractError("invalid_input", t("Script screen requires non-empty Python code"))
            meta = parse_script_header(script_source)
            rel_path = self._write_script_file(record["id"], script_source)
            record["scriptPath"] = rel_path
            record["scriptMeta"] = meta
            # Store metadata & path in SQLite; keep source on disk as the canonical file.
            stored_record = {**record, "script": None, "financialsMigrated": True}
            self.store.put_screen(workspace, stored_record, call=call)
            return {**record, "script": script_source}
        self.store.put_screen(workspace, {**record, "financialsMigrated": True}, call=call)
        return record

    def delete(self, workspace: str, screen_id: str, *, call=None) -> None:
        current = self.get(workspace, screen_id)
        self.store.delete_screen(workspace, screen_id, call=call)
        if current.get("mode") == "script":
            self._delete_script_file(screen_id)

    def migrate(self, workspaces: list[dict[str, Any]]) -> dict[str, Any]:
        """Idempotently import converted Chart screens preserving original sc-* ids."""
        migrated = 0
        skipped = 0
        for entry in workspaces:
            workspace = entry["workspaceId"]
            for position, item in enumerate(entry.get("screens") or []):
                screen_id = item["id"]
                if self.store.screen_exists(screen_id):
                    skipped += 1
                    continue
                record = {
                    "id": screen_id,
                    "name": item["name"],
                    "revision": max(1, int(item.get("revision", 1))),
                    "mode": item["mode"],
                    "scope": item["scope"],
                    "timeframe": item.get("timeframe", "1d"),
                    "conditions": item.get("conditions"),
                    "formula": item.get("formula"),
                    "script": item.get("script"),
                    "sortBy": item.get("sortBy"),
                    "sortDir": item.get("sortDir"),
                    "groupBy": item.get("groupBy"),
                    "columns": item.get("columns"),
                    "draftNote": item.get("draftNote"),
                    "legacyConditions": item.get("legacyConditions"),
                    "updatedAt": item.get("updatedAt") or now_ms(),
                }
                if record["mode"] == "script" and record.get("script"):
                    rel_path = self._write_script_file(screen_id, record["script"])
                    record["scriptPath"] = rel_path
                    try:
                        record["scriptMeta"] = parse_script_header(record["script"])
                    except ContractError:
                        record["scriptMeta"] = dict(DEFAULT_SCRIPT_META)
                    record["script"] = None
                self.store.put_screen(workspace, record, position=position)
                migrated += 1
        return {"migrated": migrated, "skipped": skipped, "screen": None}

    def copy_workspace(self, source: str, copy: str, watchlist_id_map: dict[str, str]) -> dict[str, str]:
        id_map: dict[str, str] = {}
        for position, screen in enumerate(self.all(source)):
            new_id = "sc-" + uuid.uuid4().hex[:12]
            id_map[screen["id"]] = new_id
            scope = dict(screen.get("scope") or {})
            if scope.get("kind") == "watchlist" and scope.get("watchlistId") in watchlist_id_map:
                scope["watchlistId"] = watchlist_id_map[scope["watchlistId"]]
            copied = {**screen, "id": new_id, "revision": 1, "scope": scope, "financialsMigrated": True}
            if copied.get("mode") == "script":
                src_code = copied.get("script")
                if src_code is None:
                    old_file = self.script_file(screen["id"])
                    if old_file.is_file():
                        src_code = old_file.read_text(encoding="utf-8")
                if src_code is not None:
                    copied["scriptPath"] = self._write_script_file(new_id, src_code)
                copied["script"] = None
            self.store.put_screen(copy, copied, position=position)
        return id_map

    def delete_workspace(self, workspace: str, *, preview: bool) -> list[str]:
        items = self.all(workspace)
        if preview:
            return [f"Screen · {item['name']}" for item in items]
        for item in items:
            if item.get("mode") == "script":
                self._delete_script_file(item["id"])
        return []

    # ── public action handlers ──────────────────────────────────────────────

    async def read_action(self, value: dict[str, Any], workspace: str) -> dict[str, Any]:
        if not workspace:
            raise ContractError("invalid_input", t("Screens belong to a workspace"))
        view = value.get("view", "list")
        if view == "list":
            items = self.all(workspace)
            start = offset(value)
            limit = min(int(value.get("limit") or 50), 200)
            summaries = [screen_summary(item) for item in items[start:start + limit]]
            while len(summaries) > 1 and not fits({"view": "list", "screens": summaries, "nextCursor": str(start + len(summaries))}):
                summaries.pop()
            end = start + len(summaries)
            return {
                "view": "list",
                "screens": summaries,
                "nextCursor": str(end) if end < len(items) else None,
            }
        screen_id = value.get("screenId")
        if not screen_id:
            raise ContractError("invalid_input", t("view=one needs screenId"))
        return {"view": "one", "screen": self.get(workspace, screen_id)}

    async def _normalize_scope(self, raw_scope: dict[str, Any]) -> dict[str, Any]:
        kind = raw_scope.get("kind")
        if kind == "watchlist" or raw_scope.get("watchlistId"):
            wl_id = raw_scope.get("watchlistId")
            if not wl_id:
                raise ContractError("invalid_input", t("Watchlist scope needs watchlistId"))
            return {"kind": "watchlist", "watchlistId": wl_id}
        if kind == "market" or raw_scope.get("market"):
            market_val = raw_scope.get("market") or "CN"
            if not isinstance(market_val, str) or not market_val.strip():
                raise ContractError("invalid_input", t("Invalid screen scope field {field}", field="market"))
            out: dict[str, Any] = {"kind": "market", "market": market_val.strip()}
            universe = raw_scope.get("universe")
            if universe is not None and universe != "":
                if not isinstance(universe, str) or not universe.strip():
                    raise ContractError("invalid_input", t("Invalid screen scope field {field}", field="universe"))
                out["universe"] = universe.strip()
            pool = raw_scope.get("pool")
            if pool is not None and pool != "":
                if not isinstance(pool, str) or pool.strip() not in _VALID_SCOPE_POOLS:
                    raise ContractError("invalid_input", t("Invalid screen scope field {field}", field="pool"))
                out["pool"] = pool.strip()
            venue = raw_scope.get("venue")
            if venue is not None and venue != "":
                if not isinstance(venue, str) or not venue.strip():
                    raise ContractError("invalid_input", t("Invalid screen scope field {field}", field="venue"))
                out["venue"] = venue.strip()
            market_type = raw_scope.get("marketType")
            if market_type is not None and market_type != "":
                if not isinstance(market_type, str) or market_type.strip().lower() not in _VALID_SCOPE_MARKET_TYPES:
                    raise ContractError("invalid_input", t("Invalid screen scope field {field}", field="marketType"))
                out["marketType"] = market_type.strip().lower()
            if "includeInactive" in raw_scope and raw_scope["includeInactive"] is not None:
                inc = raw_scope["includeInactive"]
                if not isinstance(inc, bool):
                    raise ContractError("invalid_input", t("Invalid screen scope field {field}", field="includeInactive"))
                if inc:
                    out["includeInactive"] = True
            return out
        if raw_scope.get("symbols"):
            records = [await self.market.public.record(sym) for sym in raw_scope["symbols"]]
            return {"kind": "instruments", "instruments": records}
        if raw_scope.get("instruments"):
            records = [self.market.instrument_record(inst) for inst in raw_scope["instruments"]]
            return {"kind": "instruments", "instruments": records}
        raise ContractError("invalid_input", t("A screen scope needs market, watchlistId, or symbols"))

    async def write_action(self, value: dict[str, Any], workspace: str | None, call=None) -> dict[str, Any]:
        operation = value["operation"]
        op = operation["op"]
        if op == "migrate":
            return self.migrate(operation.get("workspaces") or [])
        if not workspace:
            raise ContractError("invalid_input", t("Screens belong to a workspace"))
        if op == "delete":
            self.delete(workspace, operation["screenId"], call=call)
            return {"screen": None}
        if op == "save":
            mode = operation.get("mode", "formula")
            if mode == "script":
                raise ContractError("invalid_input", t("Use op=save_script to save a Python screen"))
            scope = await self._normalize_scope(operation["scope"])
            spec = {
                "name": operation["name"],
                "mode": mode,
                "scope": scope,
                "timeframe": operation.get("timeframe", "1d"),
                "conditions": operation.get("conditions"),
                "formula": operation.get("formula"),
                "sortBy": operation.get("sortBy"),
                "sortDir": operation.get("sortDir"),
                "groupBy": operation.get("groupBy"),
                "columns": operation.get("columns"),
                "draftNote": operation.get("draftNote"),
                "legacyConditions": operation.get("legacyConditions"),
            }
            saved = self.save(workspace, operation.get("screenId"), operation.get("revision"), spec, call=call)
            return {"screen": saved}
        if op == "save_script":
            scope = await self._normalize_scope(operation["scope"])
            spec = {
                "name": operation["name"],
                "mode": "script",
                "scope": scope,
                "timeframe": operation.get("timeframe", "1d"),
                "script": operation["script"],
                "sortBy": operation.get("sortBy"),
                "sortDir": operation.get("sortDir"),
                "groupBy": operation.get("groupBy"),
                "columns": operation.get("columns"),
            }
            saved = self.save(workspace, operation.get("screenId"), operation.get("revision"), spec, call=call)
            return {"screen": saved}
        raise ContractError("invalid_input", t("Unknown screen operation {op}", op=op))
