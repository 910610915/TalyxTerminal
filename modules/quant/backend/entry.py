"""Quant module declarations: 30 public actions, 1 trigger stream, 7 events, 1 setting, and data_format(7).

The public contract (`modules/quant/public/contract.json`) is generated directly from this file
via ``scripts/contracts/generate.py quant``.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import importlib
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from talyx_sdk import ContractError
from talyx_sdk.declare import Module
from talyx_sdk.i18n import t
from talyx_sdk.process import Call, Context

from . import changes, data_formats, migration
from . import models as m
from . import public_inputs as i
from . import public_results as r
from .notifications import DECLARED
from .runtime import CALL, WORKSPACE, Quant

module = Module("quant")
module.data_format(
    7,
    {
        2: data_formats.benchmarks_chosen,
        3: data_formats.archive_v03_and_reset,
        4: data_formats.upgrade_research_records,
        5: data_formats.snapshot_sequences,
        6: data_formats.upgrade_v039_compat,
        7: data_formats.upgrade_v040_compat,
    },
)
module.on_migration(
    inspect_export=migration.inspect_export,
    export_bundle=migration.export_bundle,
    inspect_import=migration.inspect_import,
    post_import=migration.post_import,
    replace_paths=migration.QUANT_REPLACE_PATHS,
    preserve_paths=migration.QUANT_PRESERVE_PATHS,
    extra_replace_paths=migration.QUANT_EXTRA_REPLACE_PATHS,
)

BACKGROUND: set[asyncio.Task] = set()
quant: Quant | None = None
state: dict[str, Any] = {}

for item in DECLARED:
    module.setting(
        item["id"],
        bool,
        True,
        title=item["title"],
        group="Notifications: " + item["group"],
        description=item["description"],
    )


async def serve(name: str, input, call: Call) -> Any:
    """Dispatch a public action for the caller's workspace with ``@module.changes`` tracking."""
    if quant is None or name not in quant.handlers:
        raise ContractError("unavailable", t("Quant is starting"))
    WORKSPACE.set(call.workspace_id)
    CALL.set(call)
    with changes.recording(state["records"], call, name), state["notebooks"].kernels.child(call):
        return await quant.handlers[name](input.model_dump(mode="json", exclude_unset=True, by_alias=True), call)


@module.changes
class QuantChanges:
    @staticmethod
    async def list(call_ids, run_id):
        return await changes.listed(state["shell"], call_ids, run_id)

    @staticmethod
    async def revert(call_id, direction):
        await changes.revert(state["shell"], call_id, direction)


# ── Developer source_language & read-only reference docs extensions ───────────
_DOCS_DIR = Path(__file__).resolve().parent.parent / "docs"
_QUANT_DOC_FILES: dict[str, str] = {
    "strategy": "strategy.md",
    "market-rules": "market_rules.md",
    "research": "research.md",
    "migration": "migration_pine_mql5.md",
}


async def _language(request, call):
    return await state["language"].invoke(request, call)


async def _read_quant_doc(request: dict[str, Any], call=None) -> dict[str, Any]:
    key = str(request.get("sourceKey") or "")
    rel = _QUANT_DOC_FILES.get(key)
    if not rel:
        raise ContractError("not_found", t("No Quant document {key}.", key=key))
    path = _DOCS_DIR / rel
    if not path.is_file():
        raise ContractError("not_found", t("No Quant document {key}.", key=key))
    content = path.read_text(encoding="utf-8")
    return {
        "sourceKey": key,
        "name": path.name,
        "canonicalUri": None,
        "content": content,
        "version": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        "language": "markdown",
        "readOnly": True,
        "context": {"contextId": "quant-docs", "projectId": None, "rootUri": None, "languageMaterials": []},
    }


async def _write_quant_doc(request: dict[str, Any], call=None) -> dict[str, Any]:
    raise ContractError("permission_denied", t("Quant reference documents are read-only."))


module.implement("developer.document_source", "quant-docs", actions={"read": _read_quant_doc, "write": _write_quant_doc})
module.implement("developer.development_support", "source_language", actions={"invoke": _language})


# ── Single trigger stream (`research_facts`) ──────────────────────────────────
@module.stream(cursor=True, trigger=True)
async def research_facts(params: m.Empty, call: Call, cursor=None) -> AsyncIterator[m.ResearchFact]:
    """Research facts of the caller's workspace (run terminal states and manual snapshot publications), from a cursor."""
    async for item in state["triggers"].follow("research", call.workspace_id, cursor):
        yield item


# ── Lifecycle hooks ───────────────────────────────────────────────────────────
def _import_services() -> None:
    for name in (
        "allocation_routes",
        "development_support",
        "library_routes",
        "notebook_routes",
        "object_routes",
        "triggers",
        "work_records",
    ):
        importlib.import_module(f".{name}", __package__)


async def _shutdown_services() -> None:
    global quant
    tasks = list(BACKGROUND)
    BACKGROUND.clear()
    current = asyncio.current_task()
    for task in tasks:
        if task is not current:
            task.cancel()
    other = [task for task in tasks if task is not current]
    if other:
        await asyncio.gather(*other, return_exceptions=True)
    notebooks = state.get("notebooks")
    if notebooks is not None:
        with contextlib.suppress(OSError, ContractError):
            await notebooks.close_all()
    shell = state.get("shell")
    if shell is not None:
        with contextlib.suppress(OSError, ContractError):
            await shell.close()
    records = state.get("records")
    if records is not None:
        with contextlib.suppress(OSError):
            records.close()
    state.clear()
    quant = None


async def _follow_workspace_closes(ctx: Context, quant_ctx: Quant) -> None:
    """Shut down a workspace's isolated worker pool and processes within <= 5 s when it closes."""
    try:
        stream = await ctx.subscribe("platform.workspace.changes")
        async for change in stream:
            if change.get("kind") == "closed" and change.get("workspaceId"):
                await quant_ctx.stop_workspace(change["workspaceId"])
    except ContractError as err:
        if err.code != "unavailable":
            raise
    except asyncio.CancelledError:
        raise
    else:
        # Host ends platform streams cleanly right before stopping the module process.
        await _shutdown_services()


@module.on_start
async def start(ctx: Context) -> None:
    global quant
    await asyncio.to_thread(_import_services)
    from .development_support import install as install_development_support
    from .notebook_routes import NotebookServices
    from .object_routes import Services, handle_actions
    from .triggers import TriggerFeed
    from .work_records import WorkRecords

    quant = Quant(ctx, await ctx.platform.storage())
    records = WorkRecords(Path(quant.data_dir))
    shell = Services(quant, records)
    await shell.store.recover()
    notebooks = NotebookServices(quant, records, shell.store, shell.common, shell.packages, ml_extras=shell.ml_extras)
    notebooks.runs = shell.run_store
    notebooks.task_links = shell.task_links
    shell.notebooks = notebooks
    shell.ml_extras.kernels = notebooks.kernels
    state.update(
        shell=shell,
        notebooks=notebooks,
        records=records,
        triggers=TriggerFeed(quant, records),
        language=install_development_support(
            quant, records, shell.store, shell.common, shell.packages, ml_extras=shell.ml_extras
        ),
    )
    handle_actions(quant, shell)
    BACKGROUND.add(asyncio.create_task(_follow_workspace_closes(ctx, quant)))

    async def sweep():
        while True:
            with contextlib.suppress(OSError):
                quant.sweep_handoff()
                shell.freeze_store.sweep_unused()
            await asyncio.sleep(3600)

    BACKGROUND.add(asyncio.create_task(sweep()))


@module.on_copy_workspace
async def copy_workspace(source: str, copy: str) -> None:
    from . import edit_files, workspace

    for obj in state["shell"].store.list(workspace_id=source):
        await edit_files.check_project(quant, obj)
    await asyncio.to_thread(
        workspace.copy_workspace,
        state["records"],
        state["shell"].library,
        source,
        copy,
        freeze_store=state["shell"].freeze_store,
        jobs=state["shell"].run_store.jobs,
    )


@module.on_delete_workspace
async def delete_workspace(workspace_id: str, *, preview: bool) -> list[str]:
    from . import workspace

    if not preview and quant is not None:
        from . import edit_files

        for obj in state["shell"].store.list(workspace_id=workspace_id):
            await edit_files.check_project(quant, obj)
        await quant.stop_workspace(workspace_id)
    return await asyncio.to_thread(
        workspace.delete_workspace,
        state["records"],
        state["shell"].library,
        workspace_id,
        preview,
        freeze_store=state["shell"].freeze_store,
        jobs=state["shell"].run_store.jobs,
    )


@module.private_routes
def routes(ctx: Context):
    """Quant panel private HTTP and WebSocket routes."""
    from fastapi import APIRouter, FastAPI
    from fastapi.responses import JSONResponse

    from .allocation_routes import mount_allocations
    from .library_routes import mount_library
    from .notebook_routes import mount_notebooks
    from .object_routes import mount

    shell, notebooks = state["shell"], state["notebooks"]
    router = APIRouter()

    @router.post("/workspace/adopt")
    async def adopt(value: dict):
        from .workspace import translate

        ids = dict(
            state["records"].db.execute(
                "SELECT original, copy FROM workspace_copies WHERE workspace=?",
                (quant.workspace(),),
            )
        )
        return translate(value, ids)

    mount(quant, state["records"], router, shell)
    mount_allocations(router, shell)
    mount_library(router, shell)
    mount_notebooks(router, notebooks)
    app = FastAPI()
    app.include_router(router)

    http_status = {
        "not_found": 404,
        "conflict": 409,
        "busy": 409,
        "payment_required": 402,
        "permission_denied": 403,
        "rate_limited": 429,
        "unavailable": 503,
        "kernel_dead": 503,
        "invalid_input": 400,
        "no_data": 400,
        "too_few_windows": 400,
        "value_outside_declared": 400,
        "unsupported": 400,
        "ambiguous": 400,
        "too_large": 400,
        "optional_package_missing": 400,
    }

    @app.exception_handler(ContractError)
    async def failed(_request, error: ContractError):
        return JSONResponse({"error": error.to_dict()}, status_code=http_status.get(error.code, 500))

    async def workspace_of(scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            headers = dict(scope.get("headers") or [])
            WORKSPACE.set((headers.get(b"x-talyx-workspace") or b"").decode() or None)
            CALL.set(None)
        await app(scope, receive, send)

    return workspace_of


# ── 7 Public Events ───────────────────────────────────────────────────────────
module.event("research_completed", m.ResearchCompletedEvent, "A Quant run reached a terminal state (completed, failed, cancelled, or interrupted).")
module.event("object_changed", m.ObjectChangedEvent, "A Quant object (signal, allocation, strategy, notebook) or folder changed.")
module.event("object_run_changed", m.ObjectRunChangedEvent, "A Quant run changed state, stage, or annotations.")
module.event("library_changed", m.LibraryChangedEvent, "An immutable snapshot library version was published, deleted, or had references switched.")
module.event("packages_changed", m.PackagesChangedEvent, "The Python 3.13 Quant overlay environment finished or cancelled installation.")
module.event("optional_packages_changed", m.OptionalPackagesChangedEvent, "An on-demand optional ML package (XGBoost or CatBoost) changed installation state.")
module.event("research_lists_changed", m.ResearchListsChangedEvent, "A shared research list was created, updated, or deleted.")


# ── Group 1: Research Objects & Folders (Actions 1-6) ─────────────────────────

@module.action(
    effects=["read"],
    examples=[{"kind": "strategy"}, {"scope": "all", "query": "momentum"}],
)
async def list_objects(input: i.ListObjects, call: Call) -> r.Objects:
    """List Quant research objects (signal, allocation, strategy, notebook) with representative runs, neutral headline numbers, folders, and counts."""
    return await serve("list_objects", input, call)


@module.action(
    effects=["read"],
    errors=["not_found", "invalid_input", "conflict"],
    examples=[
        {"objectId": "str_1234567890abcd"},
        {"objectId": "sig_1234567890abcd", "part": "options"},
        {"objectId": "not_1234567890abcd", "part": "kernel"},
    ],
)
async def read_object(input: i.ReadObject, call: Call) -> r.ObjectSummary | r.ObjectReadResult:
    """Read a Quant object (summary, options, code, notebook, data_defaults, kernel).
    Summary, code and notebook include version and projectDigest for conditional edits. Use cursor for cells or
    variable rows. Kernel running entries include session and execution identity for targeted interrupt."""
    return await serve("read_object", input, call)


@module.action(
    effects=["write"],
    errors=["invalid_input", "not_found", "conflict", "busy", "unavailable"],
    examples=[
        {"kind": "strategy", "preset": "strategy_ma_cross", "name": "MA Cross"},
        {"kind": "signal", "mode": "formula", "formula": "CSRank($close / Ref($close, 20) - 1)"},
        {"kind": "notebook", "fromRun": {"runId": "run-1234567890abcdef"}},
    ],
)
async def create_object(input: i.CreateObject, call: Call) -> r.ObjectSummary:
    """Create a signal, allocation, strategy, or notebook. Use fromVersion for a fixed snapshot or fromRun for a review notebook.
    For fromNotebook, pass the cells, previewDigest, expectedVersion and expectedProjectDigest from notebook_extract preview.
    universeCode creates universe.py, defining select_universe(as_of, candidates) returning instrument IDs.
    Pass copyOf and writeAsCode together to convert a formula while preserving the original project."""
    return await serve("create_object", input, call)


@module.action(
    effects=["write"],
    target="objectId",
    errors=["not_found", "invalid_input", "conflict", "busy", "unavailable"],
    examples=[
        {"objectId": "str_1234567890abcd", "expectedVersion": 1, "name": "MA Cross v2"},
        {"objectId": "sig_1234567890abcd", "writeAsCode": True},
    ],
)
async def update_object(input: i.UpdateObject, call: Call) -> r.ObjectUpdated:
    """Patch an object using expectedVersion. To replace existing code, send expectedProjectDigest from read_object.
    Use universeCode to replace universe.py. writeAsCode converts a saved formula and refuses to overwrite an existing script."""
    return await serve("update_object", input, call)


@module.action(
    effects=["delete", "write"],
    target="objectId",
    errors=["not_found", "busy", "conflict", "unavailable"],
    examples=[{"objectId": "str_1234567890abcd"}],
)
async def delete_object(input: i.DeleteObject, call: Call) -> r.ObjectDeleted:
    """Delete a Quant object, backing up its source directory for undo and releasing its snapshot library refs. Fails with busy while a run is active."""
    return await serve("delete_object", input, call)


@module.action(
    effects=["read"],
    errors=["not_found", "invalid_input"],
    examples=[
        {"mode": "formula", "formula": "CSRank($close / Ref($close, 20) - 1)"},
        {"mode": "sweep", "objectId": "str_1234567890abcd", "axes": [{"name": "fast", "values": [5, 10, 20]}]},
    ],
)
async def validate_object(input: i.ValidateObject, call: Call) -> r.ValidationResult:
    """Read-only precheck of formulas, parameters, signal inputs, sweep budgets or notebook extraction.
    For a code-selected pool pass mode=universe with code or objectId to check universe.py without executing it."""
    return await serve("validate_object", input, call)


# ── Group 2: Runs, Experiments, Analysis & Reads (Actions 7-12) ───────────────

@module.action(
    effects=["code", "write"],
    task=True,
    errors=["not_found", "invalid_input", "payment_required", "permission_denied", "value_outside_declared", "too_few_windows", "no_data", "unavailable", "conflict", "busy", "execution_failed", "optional_package_missing"],
    examples=[
        {"mode": "single", "objectId": "str_1234567890abcd"},
        {"mode": "sweep", "objectId": "str_1234567890abcd", "axes": [{"name": "fast", "values": [5, 10]}]},
        {"mode": "walk_forward", "objectId": "str_1234567890abcd", "axes": [{"name": "fast", "values": [5, 10]}], "windowType": "rolling", "trainMonths": 12, "testMonths": 3},
        {"mode": "notebook_backtest", "strategy": "str_1234567890abcd"},
    ],
)
async def start_run(input: i.StartRun, call: Call) -> r.RunSummary:
    """Start a Quant run (single, parameter sweep, walk-forward, or notebook_backtest) and stream compact progress until completion."""
    return await serve("start_run", input, call)


@module.action(
    effects=["code", "write"],
    target="runId",
    task=True,
    errors=["not_found", "invalid_input", "payment_required", "no_data", "conflict", "execution_failed", "unavailable"],
    examples=[
        {"runId": "run-1234567890abcdef", "kind": "lookahead"},
        {"runId": "run-1234567890abcdef", "kind": "expand_cell", "cell": 0},
        {"runId": "run-1234567890abcdef", "kind": "verify_on_ticks", "tickKind": "quotes"},
    ],
)
async def analyze_run(input: i.AnalyzeRun, call: Call) -> r.AnalyzeRunResult:
    """Run on-demand code-executing follow-up analysis (lookahead check, by_year, strategy_cost_sensitivity, sweep expand_cell, or verify_on_ticks) with neutral reporting."""
    return await serve("analyze_run", input, call)


@module.action(
    effects=["read"],
    errors=["not_found"],
    examples=[{"objectId": "str_1234567890abcd", "limit": 20}],
)
async def list_runs(input: i.ListRuns, call: Call) -> r.RunsPage:
    """List runs of a Quant object newest first with run kind, state, headline numbers, notes, stars, and published versions."""
    return await serve("list_runs", input, call)


@module.action(
    effects=["read"],
    errors=["not_found", "invalid_input", "too_large"],
    examples=[
        {"runId": "run-1234567890abcdef"},
        {"runId": "run-1234567890abcdef", "part": "chartLayer", "includeInstruments": True},
        {"runId": "run-1234567890abcdef", "part": "monte_carlo", "simulations": 500},
    ],
)
async def read_run(input: i.ReadRun, call: Call) -> r.ReadRunResult:
    """Read a run's summary, deep report section, chartLayer, code, frozen materials, or pure-memory trials (monte_carlo, cost_sensitivity, shock_preview).
    chartLayer returns an inline Chart layer or a complete FileRef for layer_chart. Page its instruments via data.nextCursor.
    Large material manifests return data.file."""
    return await serve("read_run", input, call)


@module.action(
    effects=["read"],
    errors=["not_found", "invalid_input"],
    examples=[
        {"runId": "run-1234567890abcdef", "table": "trades", "limit": 50},
        {"runId": "run-1234567890abcdef", "table": "daily", "format": "file"},
    ],
)
async def read_run_table(input: i.ReadRunTable, call: Call) -> r.RunTableResult:
    """Read a paginated or Parquet-exported table of a run (trades, orders, fills, ledger, rebalances, daily, log, crossSection, values, windows, periods, cells)."""
    return await serve("read_run_table", input, call)


@module.action(
    effects={
        "path": "op",
        "branches": {
            "cancel": {"effects": ["write"], "target": "runId"},
            "annotate": {"effects": ["write"], "target": "runId"},
            "apply": {"effects": ["write"], "target": "runId"},
            "save_shock": {"effects": ["write"], "target": "runId"},
            "delete": {"effects": ["delete", "write"], "target": "runId"},
        },
    },
    errors=["not_found", "conflict", "invalid_input", "busy", "unavailable"],
    examples=[
        {"op": "cancel", "runId": "run-1234567890abcdef"},
        {"op": "annotate", "runId": "run-1234567890abcdef", "starred": True},
        {"op": "apply", "runId": "run-1234567890abcdef", "expectedVersion": 1},
        {"op": "save_shock", "runId": "run-1234567890abcdef", "shockTarget": "US:SPY", "shockPct": -20.0},
        {"op": "delete", "runId": "run-1234567890abcdef"},
    ],
)
async def manage_run(input: i.ManageRun, call: Call) -> r.ManageRunResult:
    """Cancel, annotate, apply, save a shock scenario or delete a run. For apply, send expectedVersion and expectedProjectDigest
    from read_object. The selected run restores the project and settings together and preserves extra files."""
    return await serve("manage_run", input, call)


# ── Group 3: Global Immutable Snapshot Library & Import (Actions 13-17) ───────

@module.action(
    effects=["read"],
    errors=["not_found", "invalid_input"],
    examples=[
        {"kind": "signal"},
        {"itemId": "si_1234567890ab", "part": "summary"},
    ],
)
async def read_library(input: i.ReadLibrary, call: Call) -> r.LibraryReadResult:
    """List global immutable snapshot library items or inspect one item/version (summary, refs, version comparison, frozen source, report, file, or table).
    Page versions and refs separately with cursor. Use part=delete_impact and versionId to preview deletion.
    Read all affected references and confirm before releasing independent historical reports."""
    return await serve("read_library", input, call)


@module.action(
    effects=["read"],
    errors=["not_found", "invalid_input"],
    examples=[
        {"name": "mom_20d", "start": "2024-01-01", "end": "2024-06-30", "asOf": "2024-06-30T23:59:59Z"},
        {"versionId": "sv_1234567890abcdef", "date": "2024-06-14", "asOf": "2024-06-14T07:00:00Z"},
    ],
)
async def read_library_values(input: i.ReadLibraryValues, call: Call) -> r.ReadLibraryValuesResult:
    """Read historical or cross-sectional values of an immutable snapshot version under a single strict availableAt <= asOf anti-lookahead boundary."""
    return await serve("read_library_values", input, call)


@module.action(
    effects=["read"],
    task=True,
    errors=["invalid_input", "permission_denied", "not_found", "too_large"],
    examples=[
        {
            "filePath": "signals/alpha.csv",
            "kind": "signal",
            "columns": {"date": "date", "symbol": "symbol", "value": "score"},
            "marketHint": "CN",
            "timingRule": "closeAt",
            "nonTradingDay": "previous_close",
        }
    ],
)
async def preview_snapshot_import(input: i.PreviewSnapshotImport, call: Call) -> r.ImportPreviewResult:
    """Preview a workspace-local CSV or Parquet signal/strategy-returns file with point-in-time symbol mapping and market session timing validation.
    Specify timingRule unless columns.availableAt is supplied. Continue with cursor and unchanged inputs.
    Resolve individual rows using the returned rowKey."""
    return await serve("preview_snapshot_import", input, call)


@module.action(
    effects={
        "path": "source",
        "branches": {
            "from_run": {"effects": ["write"], "target": "runId"},
            "from_import": {"effects": ["write"]},
            "rerun": {"effects": ["code", "write"], "target": "itemId"},
        },
    },
    task=True,
    errors=["not_found", "invalid_input", "conflict", "ambiguous", "permission_denied", "too_large", "execution_failed", "unavailable", "optional_package_missing"],
    examples=[
        {"source": "from_run", "runId": "run-1234567890abcdef", "name": "mom_20d"},
        {"source": "from_import", "previewId": "imp_1234567890abcdef", "name": "ext_signal"},
        {
            "source": "from_import",
            "filePath": "returns/ext.csv",
            "kind": "strategy_returns",
            "columns": {"date": "date", "value": "ret"},
            "currency": "USD",
            "calendarId": "XNYS",
            "netOfCost": True,
            "timingRule": "closeAt",
            "name": "ext_strat",
        },
        {"source": "rerun", "itemId": "si_1234567890ab"},
    ],
)
async def publish_snapshot(input: i.PublishSnapshot, call: Call) -> r.PublishSnapshotResult:
    """Publish an immutable snapshot from an existing result, a verified import, or a rerun.
    Supply requestId to retrieve an already committed publication if its receipt was lost. A sweep requires a completed cell."""
    return await serve("publish_snapshot", input, call)


@module.action(
    effects={
        "path": "op",
        "branches": {
            "switch_refs": {"effects": ["write"], "target": "toVersionId"},
            "delete_version": {"effects": ["delete", "write"], "target": "versionId"},
        },
    },
    errors=["not_found", "conflict", "invalid_input"],
    examples=[
        {"op": "switch_refs", "fromVersionId": "sv_1111111111111111", "toVersionId": "sv_2222222222222222"},
        {"op": "delete_version", "versionId": "sv_1111111111111111"},
    ],
)
async def manage_library(input: i.ManageLibrary, call: Call) -> r.ManageLibraryResult:
    """Switch downstream object references to a newer snapshot version (undoable) or delete an unreferenced snapshot version.
    Releasing historical dependencies requires explicit confirmation and the current read_library delete_impact confirmationToken."""
    return await serve("manage_library", input, call)


# ── Group 4: Notebook Interaction (Actions 18-20) ─────────────────────────────

@module.action(
    effects=["write"],
    target="objectId",
    errors=["not_found", "invalid_input", "conflict"],
    examples=[
        {"objectId": "not_1234567890abcd", "expectedVersion": 1, "expectedProjectDigest": "digest", "op": "add", "position": "end", "cellType": "code", "source": "print(1)"},
        {"objectId": "not_1234567890abcd", "expectedVersion": 2, "expectedProjectDigest": "digest", "op": "replace", "cellId": "cell-1", "source": "print(2)"},
    ],
)
async def write_cell(input: i.WriteCell, call: Call) -> r.CellWritten:
    """Add, replace, delete, or move a cell in a Quant notebook using version and projectDigest from read_object."""
    return await serve("write_cell", input, call)


@module.action(
    effects=["code", "write"],
    target="objectId",
    task=True,
    errors=["not_found", "invalid_input", "conflict", "unavailable", "kernel_dead", "execution_failed"],
    examples=[{"objectId": "not_1234567890abcd", "cellId": "cell-1"}],
)
async def run_cell(input: i.RunCell, call: Call) -> r.CellRunResult:
    """Execute one saved code cell in the notebook's Python 3.13 kernel, linked to this task.
    timeoutSeconds marks the wait deadline in progress. Query or cancel the same task until terminal. Do not resubmit."""
    return await serve("run_cell", input, call)


@module.action(
    effects=["write"],
    target="objectId",
    errors=["not_found", "invalid_input", "conflict", "unavailable"],
    examples=[
        {"objectId": "not_1234567890abcd", "op": "interrupt", "sessionId": "session", "executionId": "execution"},
        {"objectId": "not_1234567890abcd", "op": "restart"},
    ],
)
async def control_notebook_kernel(input: i.ControlNotebookKernel, call: Call) -> r.KernelControlResult:
    """Interrupt only the active execution by sessionId and executionId. Stop and restart discard variables."""
    return await serve("control_notebook_kernel", input, call)


# ── Group 5: Freeze Layer, Lists, Folders, Resources & Packages (Actions 21-29)

@module.action(
    effects=["read"],
    task=True,
    errors=["invalid_input", "no_data", "unavailable"],
    examples=[
        {"symbols": ["US:AAPL", "US:MSFT"], "timeframe": "1d", "start": "2024-01-01", "end": "2024-06-30"},
    ],
)
async def freeze_research_bars(input: i.FreezeResearchBars, call: Call) -> r.FreezeBarsResult:
    """Freeze raw unadjusted OHLCV bars, real turnover, exact adjustment multipliers (mp/mv), and optional extras into the global read-only freeze layer."""
    return await serve("freeze_research_bars", input, call)


@module.action(
    effects={
        "path": "op",
        "branches": {
            "create": {"effects": ["write"]},
            "update": {"effects": ["write"], "target": "listId"},
            "delete": {"effects": ["delete", "write"], "target": "listId"},
        },
    },
    errors=["not_found", "conflict", "invalid_input"],
    examples=[
        {"op": "create", "name": "Tech Leaders", "symbols": ["US:AAPL", "US:MSFT"]},
        {"op": "create", "fromWatchlist": "wl-1234567890ab"},
        {"op": "update", "listId": "list-1", "add": ["US:NVDA"]},
        {"op": "delete", "listId": "list-1"},
    ],
)
async def write_research_list(input: i.WriteResearchList, call: Call) -> r.ResearchListResult:
    """Create, update, or ref-protected delete a cross-workspace shared research list (including one-click import from a Market watchlist)."""
    return await serve("write_research_list", input, call)


@module.action(
    effects={
        "path": "op",
        "branches": {
            "create": {"effects": ["write"]},
            "rename": {"effects": ["write"]},
            "delete": {"effects": ["delete", "write"]},
        },
    },
    errors=["invalid_input", "conflict", "not_found"],
    examples=[
        {"op": "create", "kind": "strategy", "name": "Momentum"},
        {"op": "rename", "kind": "strategy", "fromName": "Momentum", "name": "Trend"},
        {"op": "delete", "kind": "strategy", "name": "Trend"},
    ],
)
async def manage_folders(input: i.ManageFolders, call: Call) -> r.ManageFoldersResult:
    """Create, rename, or delete an empty Quant object folder across workspaces."""
    return await serve("manage_folders", input, call)


@module.action(
    effects=["read"],
    errors=["not_found", "invalid_input"],
    examples=[
        {"part": "presets"},
        {"part": "packages"},
        {"part": "research_lists"},
    ],
)
async def read_resources(input: i.ReadResources, call: Call) -> r.ResourcesResult:
    """Read shared Quant resources: built-in presets, common_code folder info, Python 3.13 single-environment package status, or research_lists."""
    return await serve("read_resources", input, call)


@module.action(
    effects=["code", "external", "write"],
    task=True,
    errors=["invalid_input", "unavailable", "conflict"],
    examples=[
        {"mode": "from_common_file"},
        {"mode": "add_requirements", "requirements": ["ta>=0.11"]},
    ],
)
async def install_packages(input: i.InstallPackages, call: Call) -> r.PackagesStatusResult:
    """Install extra Python 3.13 packages into an isolated ctx.environments overlay without modifying the host .venv."""
    return await serve("install_packages", input, call)


@module.action(
    "optional_packages.status",
    effects=["read"],
    examples=[{}],
)
async def optional_packages_status(input: i.OptionalPackagesStatus, call: Call) -> r.OptionalPackagesStatusResult:
    """Read availability, version, download size, disk usage, and install progress of optional tabular ML packages (XGBoost and CatBoost)."""
    return await serve("optional_packages.status", input, call)


@module.action(
    "optional_packages.install",
    effects=["external", "write"],
    callers=["user"],
    task=True,
    errors=["invalid_input", "conflict", "unavailable"],
    examples=[
        {"package": "xgboost"},
        {"package": "catboost"},
    ],
)
async def optional_packages_install(input: i.OptionalPackageAction, call: Call) -> r.OptionalPackageItem:
    """Download, hash-verify, and install one optional tabular ML package (xgboost or catboost) into Quant's isolated ml-extras store."""
    return await serve("optional_packages.install", input, call)


@module.action(
    "optional_packages.uninstall",
    effects=["delete"],
    callers=["user"],
    errors=["invalid_input", "conflict"],
    examples=[
        {"package": "xgboost"},
        {"package": "catboost"},
    ],
)
async def optional_packages_uninstall(input: i.OptionalPackageAction, call: Call) -> r.OptionalPackageItem:
    """Remove an installed optional tabular ML package (xgboost or catboost) from Quant's isolated ml-extras store."""
    return await serve("optional_packages.uninstall", input, call)


@module.action(
    effects=["read"],
    task=True,
    errors=["invalid_input", "not_found", "no_data", "unavailable", "conflict"],
    examples=[
        {
            "freezeId": "frz_1234567890abcdef",
            "formulas": ["CSRank($close / Ref($close, 20) - 1)", "-CSRank($close / Ref($close, 5) - 1)"],
            "compareAllLibrarySignals": True,
        },
        {
            "data": {"symbols": ["US:AAPL", "US:MSFT", "US:NVDA", "US:GOOGL"], "timeframe": "1d", "start": "2024-01-01"},
            "formulas": ["CSRank($close / Ref($close, 10) - 1)"],
            "cacheOnly": True,
        },
    ],
)
async def evaluate_formulas(input: i.EvaluateFormulas, call: Call) -> r.EvaluateFormulasResult:
    """Read-only batch formula screener and library correlation check (creates no objects, runs, or persisted reports)."""
    return await serve("evaluate_formulas", input, call)


@module.action(
    "import_community",
    effects=["write"],
    callers=["user"],
    errors=["invalid_input", "conflict"],
    examples=[
        {
            "itemId": "demo-ma-cross",
            "category": "strategy",
            "title": "MA Cross",  # i18n: ignore
            "payload": {"entry": "main.py", "data": {"symbols": ["US:SPY"]}},
            "files": {"main.py": "class Strategy:\n    def on_bars(self, ctx, bars):\n        pass\n"},
            "extraPackages": [],
            "conflictResolution": "ask",
            "openInWorkspace": True,
        }
    ],
)
async def import_community(input: i.CommunityImportInput, call: Call) -> r.CommunityImportResult:
    """Import a verified community strategy, signal, or allocation into the active workspace."""
    return await serve("import_community", input, call)
