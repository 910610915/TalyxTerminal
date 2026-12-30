"""Subprocess startup bootstrap for Quant on-demand ML extras and macOS libomp preload.

Uses stdlib only so it can be shared by ``engine_worker.py``, ``kernel_launch.py``,
``research_process.py``, and ``ml_extras.py`` verification subprocesses without duplicating logic.
"""
from __future__ import annotations

import ctypes
import os
import sys
from collections.abc import Callable
from pathlib import Path

ML_EXTRAS_PATHS_ENV = "TALYX_QUANT_ML_EXTRAS_PATHS"
LIBOMP_PATH_ENV = "TALYX_LIBOMP_PATH"


def parse_ml_extras_paths(raw: str | None = None) -> list[str]:
    """Split ``TALYX_QUANT_ML_EXTRAS_PATHS`` into unique, ordered directory strings."""
    value = os.environ.get(ML_EXTRAS_PATHS_ENV, "") if raw is None else raw
    if not value:
        return []
    seen: set[str] = set()
    result: list[str] = []
    for part in value.split(os.pathsep):
        cleaned = part.strip()
        if not cleaned:
            continue
        key = os.path.normcase(os.path.abspath(cleaned))
        if key in seen:
            continue
        seen.add(key)
        result.append(cleaned)
    return result


def preload_macos_libomp(
    raw: str | None = None,
    *,
    platform_name: str | None = None,
    loader: Callable[..., object] | None = None,
) -> str | None:
    """On macOS, preload bundled ``libomp.dylib`` with ``RTLD_GLOBAL`` when configured."""
    if (platform_name or sys.platform) != "darwin":
        return None
    libomp_path = (os.environ.get(LIBOMP_PATH_ENV, "") if raw is None else raw).strip()
    if not libomp_path or not Path(libomp_path).is_file():
        return None
    cdll_loader = loader or ctypes.CDLL
    cdll_loader(libomp_path, mode=ctypes.RTLD_GLOBAL)
    return libomp_path


def append_ml_extras_paths(
    raw: str | None = None,
    *,
    target_sys_path: list[str] | None = None,
    require_exists: bool = True,
) -> list[str]:
    """Append installed ML extras ``site-packages`` paths at the tail of ``sys.path``.

    Must run AFTER Python ``site`` initialization so ML extras always rank strictly below
    both user ``common/requirements.txt`` overlays and the host ``.venv``.
    """
    paths = target_sys_path if target_sys_path is not None else sys.path
    existing = {os.path.normcase(os.path.abspath(entry)) for entry in paths if entry}
    appended: list[str] = []
    for candidate in parse_ml_extras_paths(raw):
        if require_exists and not Path(candidate).is_dir():
            continue
        norm = os.path.normcase(os.path.abspath(candidate))
        if norm in existing:
            continue
        paths.append(candidate)
        existing.add(norm)
        appended.append(candidate)
    return appended


def apply_ml_extras_runtime() -> list[str]:
    """Preload macOS ``libomp.dylib`` (if present) and append ``TALYX_QUANT_ML_EXTRAS_PATHS``."""
    preload_macos_libomp()
    return append_ml_extras_paths()
