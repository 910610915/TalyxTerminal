"""One Pine worker process, seen from the Host.

Protocol (JSON lines). Host to worker:
- ``{"op": "series", "series", "syminfo", "bars"}`` sets a series' closed bars (columns time,
  open, high, low, close, volume); instances on an earlier window of that key stop.
- ``{"op": "start", "id", "series", "path", "root", "params"}`` starts an instance on a series.
- ``{"op": "bar", "series", "bar", "closed"}`` a closed bar or the forming bar.
- ``{"op": "stop", "id"}``, ``{"op": "drop", "series"}``.
- ``{"op": "feed", "symbol", "timeframe", "kind": "replace", "file", "count", "tail", "forming"}``
  or ``{..., "kind": "bar", "bar", "closed"}``: another symbol's or timeframe's bars for
  ``request.security``: the history in a file (``history.py``, ``count`` rows), then the bars
  after it (``tail``, bars with time, closeTime, open, high, low, close, volume).
- ``{"op": "feed_failed", "symbol", "timeframe", "message"}``: Chart cannot supply that feed.
- ``{"op": "describe", "request", "path", "root"}``.
Worker to Host: ``{"op": "ready"}`` once; ``{"id", "op": replace|append|update, "time", "values",
"colors", "meta"?, "behindChart"?, "noScale"?, "drawings"?, "drawingChanges"?}`` (every drawing, on a replace or the first
time there are any; after that the ones made or changed and the ids gone, per family:
``{family: {"set", "drop"}}``),
``{"id", "op": "error", "code", "message", "line"}`` and ``{"id", "op": "need", "symbol", "timeframe"}`` (a request.security context of the
instance: it waits for that feed) per instance; ``{"reply", "ok" | "error"}`` for describe.
"""
from __future__ import annotations

import asyncio
import itertools
import logging
import os
import sys
from collections.abc import Callable
from pathlib import Path

import orjson
from talyx_sdk.jobs import Job, spawn

LOG = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[4]
LINE_LIMIT = 256 * 1024 * 1024
OFFLOAD_BYTES = 65_536


def _encode_message(message: dict) -> bytes:
    return orjson.dumps(message, option=orjson.OPT_NON_STR_KEYS) + b"\n"


def extract_log_error_summary(tail: str, max_chars: int = 400) -> str:
    """Extract the most recent traceback error summary (location + exception line) from a Pine worker log tail."""
    lines = [line.rstrip() for line in tail.splitlines() if line.strip()]
    if not lines:
        return ""
    tb_index = -1
    for idx in range(len(lines) - 1, -1, -1):
        if lines[idx].lstrip().startswith("Traceback (most recent call last):"):
            tb_index = idx
            break
    if tb_index >= 0:
        tb_lines = lines[tb_index + 1:]
        err_line = tb_lines[-1].strip() if tb_lines else ""
        frame_line = next((line.strip() for line in reversed(tb_lines[:-1]) if line.lstrip().startswith('File "')), "")
        summary = f"{err_line} ({frame_line})" if frame_line and err_line else (err_line or frame_line)
        return summary[:max_chars]
    # No standard Python traceback header: never scrape arbitrary stdout/print lines (e.g. "0").
    return ""


class WorkerGone(RuntimeError):
    pass


class PineProcess:
    """``on_message`` receives each instance message; ``on_exit`` runs when the process ends
    without being closed (it died or was killed for a stuck script)."""

    def __init__(self, sites: tuple[str, ...], log: Path, feeds: Path, pycache: Path,
                 on_message: Callable[[dict], None], on_exit: Callable[[], None]):
        """``pycache``: where the process and its children keep compiled code, PyneCore's transformed
        scripts among it: transforming a script anew took about 60 ms of each run."""
        self.sites, self.log, self.feeds, self.pycache = sites, log, feeds, pycache
        self.on_message, self.on_exit = on_message, on_exit
        self.process: asyncio.subprocess.Process | None = None
        self.job: Job | None = None     # the worker and the processes its scripts start end together
        self.replies: dict[int, asyncio.Future] = {}
        self.requests = itertools.count()
        self.closing = False
        self.reader: asyncio.Task | None = None
        self.writer: asyncio.Task | None = None
        self._outbox: asyncio.Queue[dict | None] = asyncio.Queue()

    async def start(self) -> None:
        self.log.parent.mkdir(parents=True, exist_ok=True)
        with self.log.open("ab") as stderr:
            self.process, self.job = await spawn(
                [sys.executable, "-m", "modules.chart.backend.pine.worker", str(self.feeds), *self.sites],
                cwd=ROOT, env={
                    **os.environ,
                    "PYTHONPYCACHEPREFIX": str(self.pycache),
                    "PYTHONUTF8": "1",
                    "PYTHONIOENCODING": "utf-8:replace",
                    "TALYX_PINE_LOG": str(self.log),
                },
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=stderr, limit=LINE_LIMIT)
        ready = orjson.loads(await self.process.stdout.readline())
        assert ready == {"op": "ready"}
        self.writer = asyncio.create_task(self._write())
        self.reader = asyncio.create_task(self._read())

    def log_tail(self, limit: int = 2400) -> str:
        try:
            data = self.log.read_bytes()
            return data[-limit:].decode("utf-8", errors="replace").strip()
        except OSError:
            return ""

    def _log_tail(self, limit: int = 1200) -> str:
        return self.log_tail(limit)

    async def _read(self) -> None:
        cancelled = False
        try:
            async for line in self.process.stdout:
                try:
                    message = await asyncio.to_thread(orjson.loads, line) if len(line) > OFFLOAD_BYTES else orjson.loads(line)
                    if "reply" in message:
                        future = self.replies.pop(message["reply"], None)
                        if future is not None and not future.cancelled():
                            future.set_result(message)
                    else:
                        self.on_message(message)
                except Exception:  # noqa: BLE001 -- keep reader loop alive across single bad message/callback
                    LOG.exception("Pine worker message handling failed (%s)", self.log.name)
        except asyncio.CancelledError:
            cancelled = True
            raise
        except Exception:  # noqa: BLE001 -- ensure cleanup runs on stdout read failure
            LOG.exception("Pine worker stdout reader failed (%s)", self.log.name)
        finally:
            if self.writer is not None and not self.writer.done():
                self._outbox.put_nowait(None)
            code = None
            if not cancelled and self.process is not None:
                code = await self.process.wait()
            for future in self.replies.values():
                if not future.cancelled() and not future.done():
                    future.set_exception(WorkerGone("The Pine worker stopped"))
            self.replies.clear()
            if not self.closing and not cancelled:
                tail = self._log_tail()
                LOG.warning("Pine worker exited unexpectedly (%s, code=%s)%s",
                            self.log.name, code, f": {tail}" if tail else "")
                if self.job is not None:
                    self.job.close()
                self.on_exit()
            elif cancelled and not self.closing and self.job is not None:
                self.job.terminate()
                self.job.close()

    async def _write(self) -> None:
        while True:
            message = await self._outbox.get()
            if message is None:
                return
            if self.process is None or self.process.stdin is None or self.process.stdin.is_closing():
                return
            try:
                if message.get("op") in ("series", "feed"):
                    payload = await asyncio.to_thread(_encode_message, message)
                else:
                    payload = _encode_message(message)
            except (TypeError, ValueError):
                LOG.exception("Pine worker failed to serialize %s message (%s)", message.get("op"), self.log.name)
                continue
            if self.process is None or self.process.stdin is None or self.process.stdin.is_closing():
                return
            try:
                self.process.stdin.write(payload)
                drain = getattr(self.process.stdin, "drain", None)
                if drain is not None:
                    await drain()
            except (BrokenPipeError, ConnectionResetError, OSError):
                LOG.debug("Pine worker stdin closed before send (%s)", self.log.name)
                return

    def send(self, message: dict) -> None:
        if self.closing or self.process is None or self.process.stdin is None or self.process.stdin.is_closing():
            return
        self._outbox.put_nowait(message)

    def _assert_alive(self) -> None:
        if (
            self.closing
            or self.process is None
            or self.process.stdin is None
            or self.process.stdin.is_closing()
            or (self.reader is not None and self.reader.done())
        ):
            raise WorkerGone("The Pine worker stopped")

    async def describe(self, path: Path, root: Path | None) -> dict:
        self._assert_alive()
        request = next(self.requests)
        future = self.replies[request] = asyncio.get_running_loop().create_future()
        self.send({"op": "describe", "request": request, "path": str(path), "root": str(root) if root else None})
        try:
            return await future
        finally:
            self.replies.pop(request, None)

    async def smoke(self, path: Path, root: Path | None) -> dict:
        self._assert_alive()
        request = next(self.requests)
        future = self.replies[request] = asyncio.get_running_loop().create_future()
        self.send({"op": "smoke", "request": request, "path": str(path), "root": str(root) if root else None})
        try:
            return await future
        finally:
            self.replies.pop(request, None)

    def kill(self) -> None:
        """Ends the process and what its scripts started; ``on_exit`` follows (a stuck user script)."""
        self.job.terminate()

    async def close(self) -> None:
        self.closing = True
        self._outbox.put_nowait(None)
        if self.writer is not None:
            self.writer.cancel()
            await asyncio.gather(self.writer, return_exceptions=True)
        self.job.terminate()
        await self.process.wait()
        await self.job.ended()
        self.job.close()
        if self.reader is not None:
            await self.reader
