"""Settings inspection, time helpers, and summary formatting delegated via ``AdapterRegistry``."""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from .domain_registry import AdapterRegistry


def timestamp(ms: int | float) -> str:
    """Convert epoch milliseconds to an ISO-8601 UTC timestamp string."""
    return datetime.fromtimestamp(float(ms) / 1000.0, tz=UTC).isoformat().replace("+00:00", "Z")


def milliseconds(value: str | int | float, *, end: bool = False) -> int:
    """Parse an ISO-8601 UTC timestamp string (or numeric ms) into epoch milliseconds.

    When ``end=True`` and ``value`` is a date-only string (``YYYY-MM-DD``), returns the
    inclusive end of that UTC day (``23:59:59.999Z``).
    """
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip()
    is_date_only = len(text) == 10 and text[4] == "-" and text[7] == "-"
    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    ms = int(round(dt.timestamp() * 1000.0))
    if end and is_date_only:
        ms += 86_400_000 - 1
    return ms


def summarize_object(
    obj: dict[str, Any],
    *,
    registry: AdapterRegistry,
    runs: list[dict[str, Any]] | None = None,
    refs: list[dict[str, Any]] | None = None,
    published_run_ids: set[str] | None = None,
    published_versions: list[dict[str, Any]] | None = None,
    code_errors: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build the canonical ``ObjectSummary`` payload for ``list_objects`` / ``read_object`` / ``create_object`` / ``update_object``."""
    from .object_history import latest_run, metrics_of, representative_run

    all_runs = runs or []
    versions = list(published_versions or [])
    ver_by_run: dict[str, int] = {}
    for ver in versions:
        rid = ver.get("runId")
        vnum = ver.get("version")
        if rid and isinstance(vnum, int) and vnum > ver_by_run.get(rid, 0):
            ver_by_run[rid] = vnum
    pub_ids = set(published_run_ids or set()) | set(ver_by_run.keys())

    rep = representative_run(all_runs, published_run_ids=pub_ids)
    lat = latest_run(all_runs)

    def _run_brief(run: dict[str, Any] | None) -> dict[str, Any] | None:
        if run is None:
            return None
        rid = run["id"]
        ver_num = ver_by_run.get(rid)
        brief: dict[str, Any] = {
            "runId": rid,
            "number": run.get("number", 0),
            "runKind": run.get("runKind", "single"),
            "state": run.get("state", "completed"),
            "numbers": metrics_of(run, registry),
            "createdAt": run.get("createdAt"),
            "starred": bool(run.get("starred", False)),
            "published": rid in pub_ids,
            "lookaheadBadge": run.get("lookaheadBadge"),
        }
        if ver_num is not None:
            brief["version"] = f"v{ver_num}"
        if run.get("note"):
            brief["note"] = run["note"]
        return brief

    valid_runs = [r for r in all_runs if not r.get("deleted") and r.get("runKind") != "notebook_backtest"]
    library_summary: dict[str, Any] | None = None
    if versions:
        sorted_vers = sorted(versions, key=lambda v: (int(v.get("createdAt") or 0), int(v.get("version") or 0)), reverse=True)
        library_summary = {
            "versions": [
                {
                    "versionId": str(v.get("versionId") or ""),
                    "version": int(v.get("version") or 1),
                    "state": "fixed",
                    "auto": False,
                }
                for v in sorted_vers
            ],
            "text": f"v{int(sorted_vers[0].get('version') or 1)}",
        }

    settings = obj.get("settings") or {}
    out: dict[str, Any] = {
        "objectId": obj["id"],
        "kind": obj["kind"],
        "name": obj["name"],
        "folder": obj.get("folder"),
        "mode": obj.get("mode"),
        "workspaceId": obj["workspaceId"],
        "version": int(obj.get("version", 1)),
        "entry": obj.get("entry"),
        "settings": settings,
        "libraryInputs": settings.get("libraryInputs") or {},
        "refs": refs or [],
        "codeErrors": code_errors or [],
        "runsCount": len(valid_runs),
        "library": library_summary,
        "representativeRun": _run_brief(rep),
        "latestRun": _run_brief(lat),
        "createdAt": obj.get("createdAt"),
        "updatedAt": obj.get("updatedAt"),
    }
    if obj.get("directory") is not None:
        out["directory"] = obj["directory"]
    return out
