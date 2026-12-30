"""The environment a language server analyses a document against, as a development support declares it.

A support that lists the `language` capability answers `invoke(capability="language", command="environment")` with
`environment` (`python.interpreterPath`, and `python.environmentPath` when it is a virtual environment) and
`languageMaterials`: `python-path` (a folder imports resolve against, in addition to the environment's own packages),
`python-path-scope` (`declared`: those folders are all the supports adds, no folder is added on its own) and
`python-analysis` (`typeCheckingMode`). Anything else in the list is ignored.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

MODES = {"off", "basic", "standard", "strict", "recommended", "all"}
DEFAULT_MODE = "standard"


def language_spec(output: dict | None) -> dict | None:
    """The interpreter and import folders from one support's answer; None when it names no Python."""
    output = output or {}
    env_block = output.get("environment") or {}
    python = env_block.get("python") or {}
    interpreter = python.get("interpreterPath")
    if not isinstance(interpreter, str) or not interpreter:
        return None
    paths: list[str] = []
    declared, mode = False, DEFAULT_MODE
    for item in output.get("languageMaterials") or []:
        kind = item.get("kind") if isinstance(item, dict) else None
        if kind == "python-path" and isinstance(item.get("path"), str) and item["path"] not in paths:
            paths.append(item["path"])
        elif kind == "python-path-scope":
            declared = item.get("scope") == "declared"
        elif kind == "python-analysis" and item.get("typeCheckingMode") in MODES:
            mode = item["typeCheckingMode"]
    result = {"interpreter": interpreter, "environment": python.get("environmentPath"), "paths": paths, "declared": declared, "mode": mode}
    root_path = env_block.get("rootPath")
    if isinstance(root_path, str) and root_path:
        result["rootPath"] = root_path
    return result


def _norm_path(raw: str | Path) -> str:
    return os.path.normcase(os.path.abspath(str(raw)))


def environment_key(spec: dict) -> str:
    """One language server per interpreter, wherever the importing folder is."""
    return hashlib.sha256(os.path.normcase(os.path.abspath(spec["interpreter"])).encode()).hexdigest()[:24]


def packages_stamp(spec: dict) -> str:
    """Changes when packages are installed into or removed from the environment or extra paths, so its server restarts."""
    root = Path(spec["environment"] or Path(spec["interpreter"]).parent.parent)
    stamps: list[str] = []
    seen: set[str] = set()
    for candidate in (root / "Lib" / "site-packages", *sorted((root / "lib").glob("python*/site-packages"))):
        try:
            stamps.append(f"{candidate}:{candidate.stat().st_mtime_ns}")
            seen.add(_norm_path(candidate))
        except OSError:
            continue
    raw_root = spec.get("rootPath")
    project_root = _norm_path(raw_root) if isinstance(raw_root, str) and raw_root else None
    for raw_path in spec.get("paths") or ():
        if not isinstance(raw_path, str) or not raw_path:
            continue
        norm = _norm_path(raw_path)
        if norm in seen or (project_root is not None and norm == project_root):
            continue
        seen.add(norm)
        candidate = Path(raw_path)
        try:
            stamps.append(f"path:{norm}:{candidate.stat().st_mtime_ns}")
        except OSError:
            stamps.append(f"path:{norm}:missing")
    return "|".join(stamps)
