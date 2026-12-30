"""Cross-platform helpers for opening folders and revealing files in the system file manager."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

from .jobs import spawn_detached

__all__ = ["open_folder", "reveal_file"]


def open_folder(path: str | Path) -> None:
    """Open an existing directory in the OS file manager (detached from the caller's process tree)."""
    target = Path(path).resolve()
    if not target.exists():
        raise FileNotFoundError(str(target))
    if not target.is_dir():
        raise NotADirectoryError(str(target))
    if sys.platform == "win32":
        os.startfile(str(target))
        return
    if sys.platform == "darwin":
        spawn_detached(["/usr/bin/open", str(target)])
        return
    opener = shutil.which("xdg-open")
    if opener is None:
        raise OSError(f"No file manager opener is available on {sys.platform}")
    spawn_detached([opener, str(target)])


def reveal_file(path: str | Path) -> None:
    """Highlight an existing file (or folder) in the OS file manager without inheriting caller pipes."""
    target = Path(path).resolve()
    if not target.exists():
        raise FileNotFoundError(str(target))
    if sys.platform == "win32":
        spawn_detached(["explorer.exe", "/select,", str(target)])
        return
    if sys.platform == "darwin":
        spawn_detached(["/usr/bin/open", "-R", str(target)])
        return
    folder = target.parent if target.is_file() else target
    open_folder(folder)
