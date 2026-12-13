"""Shared subprocess support helpers (`write_support`, `environment`) used by Quant notebook kernels."""
from __future__ import annotations

import os
import shutil
from pathlib import Path

from talyx_sdk import talyx_call

from .project_paths import with_repo_pythonpath


def write_support(directory):
    """The one-file client with which a child process calls platform capabilities, kept in a folder only the Host writes."""
    support = Path(directory) / "support"
    support.mkdir(exist_ok=True)
    shutil.copyfile(talyx_call.__file__, support / "talyx_call.py")
    return support


def environment():
    env = {
        key: os.environ[key]
        for key in (
            "SystemRoot", "WINDIR", "TEMP", "TMP", "PATH", "COMSPEC", "PATHEXT",
            "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TALYX_LANGUAGE", "TALYX_LOCALES",
        )
        if key in os.environ
    }
    env.update(
        OMP_NUM_THREADS="1",
        OPENBLAS_NUM_THREADS="1",
        MKL_NUM_THREADS="1",
        NUMEXPR_NUM_THREADS="1",
        MPLBACKEND="Agg",
        PYTHONUNBUFFERED="1",
        PYTHONUTF8="1",
        PYTHONIOENCODING="utf-8",
        PYTHONDONTWRITEBYTECODE="1",
    )
    return with_repo_pythonpath(env)
