"""The unified Python 3.13 host environment for Quant native checks.

All retained Quant core packages live directly in the repository's `.venv` (locked by root `uv.lock`).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
QUANT = ROOT / "modules" / "quant"
SMOKE = ROOT / "output" / "native-smoke"


def smoke_dir() -> Path:
    override = os.environ.get("TALYX_NATIVE_CACHE_DIR")
    return Path(override) if override else SMOKE


def host_python() -> Path:
    override = os.environ.get("TALYX_NATIVE_PYTHON")
    if override:
        return Path(override)
    venv_python = ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    return venv_python if venv_python.is_file() else Path(sys.executable)


def environment(lock_name: str | None = None, python: str | None = None) -> Path:
    """Return the unified Python 3.13 host interpreter (optional legacy args accepted and ignored)."""
    del lock_name, python
    return host_python()
