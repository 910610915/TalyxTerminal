"""Shared subprocess support helpers (`write_support`, `environment`) used by Quant worker & kernel processes."""
from __future__ import annotations

import os
import shutil
from collections.abc import Sequence
from pathlib import Path

from talyx_sdk import talyx_call

from ..native.ml_runtime import (
    LIBOMP_PATH_ENV,
    ML_EXTRAS_PATHS_ENV,
    append_ml_extras_paths,
    apply_ml_extras_runtime,
    parse_ml_extras_paths,
    preload_macos_libomp,
)
from .project_paths import with_repo_pythonpath

__all__ = [
    "ENVIRONMENT_VARIABLES",
    "LIBOMP_PATH_ENV",
    "ML_EXTRAS_PATHS_ENV",
    "append_ml_extras_paths",
    "apply_ml_extras_runtime",
    "environment",
    "parse_ml_extras_paths",
    "preload_macos_libomp",
    "write_support",
]

ENVIRONMENT_VARIABLES = (
    "SystemRoot", "WINDIR", "TEMP", "TMP", "PATH", "COMSPEC", "PATHEXT",
    "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TALYX_LANGUAGE", "TALYX_LOCALES",
    "HOME", "USER", "LOGNAME", "TMPDIR", "LANG", "LC_ALL",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "DYLD_FALLBACK_LIBRARY_PATH", LIBOMP_PATH_ENV,
    "TALYX_NODE_EXECUTABLE", "TALYX_NODE_RUN_AS_NODE",
)


def write_support(directory):
    """The one-file client with which a child process calls platform capabilities, kept in a folder only the Host writes."""
    support = Path(directory) / "support"
    support.mkdir(exist_ok=True)
    shutil.copyfile(talyx_call.__file__, support / "talyx_call.py")
    return support


def environment(*, ml_extras_paths: Sequence[str] | None = None):
    env = {
        key: os.environ[key]
        for key in ENVIRONMENT_VARIABLES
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
    cleaned_extras = [str(p).strip() for p in (ml_extras_paths or ()) if str(p).strip()]
    if cleaned_extras:
        env[ML_EXTRAS_PATHS_ENV] = os.pathsep.join(cleaned_extras)
    return with_repo_pythonpath(env)
