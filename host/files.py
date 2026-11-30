"""The platform's one way to write a file that must never be seen half written."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import orjson
from talyx_sdk.atomic import write_atomic as write_atomic

# The platform's dictionaries (the Host's words, the window's shell, the SDK's components, the tray), like a module's.
PLATFORM_DIRECTORY = Path(__file__).resolve().parent
PLATFORM_LOCALES = {"zh-CN": "locales/zh-CN.json"}


def platform_locale_files() -> dict[str, Path]:
    return {language: PLATFORM_DIRECTORY / path for language, path in PLATFORM_LOCALES.items()}


def default_data_dir() -> Path:
    """``TALYX_DATA_DIR``, else the daily data root."""
    return Path(os.environ.get("TALYX_DATA_DIR") or Path(__file__).resolve().parents[1] / "data" / "store").resolve()


def write_json(path: Path, value) -> None:
    """``value`` as JSON, written in one step."""
    write_atomic(path, orjson.dumps(value))


async def finish_before_cancel(operation):
    """Finish this commit or rollback before giving cancellation back to its caller."""
    work = asyncio.create_task(operation)
    cancelled = False
    while not work.done():
        try:
            await asyncio.shield(work)
        except asyncio.CancelledError:
            cancelled = True
    result = work.result()
    if cancelled:
        raise asyncio.CancelledError
    return result
