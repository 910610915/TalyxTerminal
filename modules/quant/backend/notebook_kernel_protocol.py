"""Notebook kernel protocol primitives: cross-platform interrupts, panel queues, and message builders."""
from __future__ import annotations

import ast
import asyncio
import ctypes
import inspect
import json
import os
import signal
import sys
from collections.abc import Callable
from typing import Any
from uuid import uuid4

READY_SECONDS = 180
PANEL_QUEUE = 20000
PREVIEW = 120
STATES = ("preparing", "starting", "idle", "busy", "restarting", "dead")
PROCESS_FREE = ("MPLBACKEND", "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS")


class InterruptEvent:
    """Cross-platform kernel interrupt handle: Windows named event or POSIX ``SIGINT``."""

    def __init__(
        self,
        *,
        pid: int | None = None,
        platform: str | None = None,
        killer: Callable[[int, int], None] | None = None,
    ) -> None:
        self._platform = platform or sys.platform
        self._killer = killer or os.kill
        self.pid: int | None = pid
        self.name: str | None = None
        self.handle: int | None = None
        if self._platform == "win32":
            self.name = "Local\\talyx-kernel-" + uuid4().hex
            kernel32 = ctypes.windll.kernel32
            kernel32.CreateEventW.restype = ctypes.c_void_p
            kernel32.CreateEventW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_wchar_p]
            kernel32.SetEvent.argtypes = kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            self.handle = kernel32.CreateEventW(None, True, False, self.name)
            if not self.handle:
                raise ctypes.WinError()

    def attach_pid(self, pid: int) -> None:
        """Bind the launched kernel PID (used on POSIX/macOS to send ``signal.SIGINT``)."""
        self.pid = int(pid)

    def set(self) -> None:
        if self._platform == "win32":
            if not self.handle:
                return
            if not ctypes.windll.kernel32.SetEvent(self.handle):
                raise ctypes.WinError()
            return
        if self.pid is None:
            raise RuntimeError("Kernel process PID is not attached for POSIX interrupt")
        try:
            self._killer(self.pid, signal.SIGINT)
        except ProcessLookupError:
            return

    def close(self) -> None:
        if self._platform == "win32":
            handle, self.handle = self.handle, None
            if handle:
                ctypes.windll.kernel32.CloseHandle(handle)
        else:
            self.pid = None


def stream_output(content: dict[str, Any]) -> dict[str, Any]:
    return {"output_type": "stream", "name": content["name"], "text": content["text"]}


def data_output(kind: str, content: dict[str, Any]) -> dict[str, Any]:
    output: dict[str, Any] = {"output_type": kind, "data": content["data"], "metadata": content["metadata"]}
    if kind == "execute_result":
        output["execution_count"] = content["execution_count"]
    return output


def display_id(content: dict[str, Any]) -> str | None:
    """Display id referenced by a later ``update_display_data`` message, if present."""
    transient = content.get("transient")
    if isinstance(transient, dict):
        return transient.get("display_id")
    return None


def error_output(content: dict[str, Any]) -> dict[str, Any]:
    return {
        "output_type": "error",
        "ename": content["ename"],
        "evalue": content["evalue"],
        "traceback": content["traceback"],
    }


class Panel:
    """One panel's connection: messages wait in its queue until its socket sends them."""

    def __init__(self, panel_id: str) -> None:
        self.id = panel_id
        self.queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(PANEL_QUEUE)
        self.dropped = False


def start_accepts_activity_kwargs(start_fn: Any) -> bool:
    """Return True when ``ctx.start`` accepts ``workspace`` and ``report_activity`` keyword arguments."""
    try:
        params = inspect.signature(start_fn).parameters
    except (TypeError, ValueError):
        return False
    if any(param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values()):
        return True
    return "workspace" in params and "report_activity" in params


def parse_variables_reply(content: dict[str, Any]) -> dict[str, Any] | None:
    """Parse ``__talyx_vars__()`` user_expression payload from an ``execute_reply``."""
    try:
        shown = content["user_expressions"]["v"]
        if shown["status"] != "ok":
            return None
        found = json.loads(ast.literal_eval(shown["data"]["text/plain"]))
    except (KeyError, ValueError, SyntaxError, TypeError):
        return None
    return found if isinstance(found, dict) else None


def parse_table_reply(content: dict[str, Any]) -> dict[str, Any] | None:
    """Parse ``__talyx_table__()`` user_expression payload from an ``execute_reply``."""
    try:
        parsed = json.loads(ast.literal_eval(content["user_expressions"]["v"]["data"]["text/plain"]))
    except (KeyError, ValueError, SyntaxError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None
