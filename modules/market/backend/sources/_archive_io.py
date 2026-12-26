"""Shared streaming archive download, multi-member gzip line streaming, and temp-dir cleanup helpers."""

from __future__ import annotations

import asyncio
import io
import shutil
import tempfile
import zlib
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from ..common import MarketError

DEFAULT_CHUNK_BYTES = 256 * 1024
DEFAULT_SPOOL_MEMORY_BYTES = 8 * 1024 * 1024
SOURCE_TMP_SUBDIRS: tuple[str, ...] = ("gate-spill", "mt5-ipc")
ARCHIVE_RETRY_BACKOFFS: tuple[float, ...] = (0.3, 0.8)
_NON_RETRYABLE_REASONS: frozenset[str] = frozenset(
    {"proxy_auth_failed", "proxy_unreachable", "unreadable_json", "non_public_target"}
)


def is_retryable_transport_error(exc: BaseException) -> bool:
    """True for transient transport/502-504 ``MarketError`` failures safe to retry on idempotent GETs."""
    if not isinstance(exc, MarketError) or exc.code not in ("source_unavailable", "network_unreachable"):
        return False
    if exc.status is not None and exc.status not in (502, 503, 504):
        return False
    details = exc.details if isinstance(exc.details, dict) else {}
    if details.get("kind") == "config_error":
        return False
    return details.get("reason") not in _NON_RETRYABLE_REASONS


def cleanup_source_tmp_dirs(root: Path | None) -> int:
    """Remove orphaned temporary files/directories left behind by high-frequency source adapters on startup."""
    if root is None:
        return 0
    tmp_root = Path(root) / "tmp"
    if not tmp_root.is_dir():
        return 0
    removed = 0
    for sub in SOURCE_TMP_SUBDIRS:
        sub_dir = tmp_root / sub
        if not sub_dir.is_dir():
            continue
        for child in list(sub_dir.iterdir()):
            with suppress(OSError):
                if child.is_dir():
                    shutil.rmtree(child, ignore_errors=False)
                else:
                    child.unlink(missing_ok=True)
                removed += 1
    return removed


class ChunkedGzipLineStreamer:
    """Incremental chunked multi-member gzip (or auto-detected plain CSV) line streamer."""

    def __init__(
        self,
        on_line: Callable[[bytes], None],
        *,
        auto_detect_gzip: bool = False,
    ) -> None:
        self._on_line = on_line
        self._is_gzip: bool | None = None if auto_detect_gzip else True
        self._decompressor: zlib._Decompress | None = (
            None if auto_detect_gzip else zlib.decompressobj(16 + zlib.MAX_WBITS)
        )
        self._fed_any = False
        self._saw_eof = False
        self._pending = b""

    def _consume_text(self, data: bytes) -> None:
        if not data:
            return
        buf = self._pending + data
        pos = 0
        while True:
            nl = buf.find(b"\n", pos)
            if nl < 0:
                self._pending = buf[pos:]
                return
            self._on_line(buf[pos:nl])
            pos = nl + 1

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        if self._is_gzip is None:
            combined = self._pending + chunk
            if len(combined) < 2:
                self._pending = combined
                return
            self._pending = b""
            self._is_gzip = combined[:2] == b"\x1f\x8b"
            if self._is_gzip:
                self._decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
            data = combined
        else:
            data = chunk
        self._fed_any = True
        if not self._is_gzip:
            self._consume_text(data)
            return
        assert self._decompressor is not None
        while data:
            self._saw_eof = False
            out = self._decompressor.decompress(data)
            if out:
                self._consume_text(out)
            if self._decompressor.eof:
                self._saw_eof = True
                leftover = self._decompressor.unused_data
                self._decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
                data = leftover
            else:
                break

    def finish(self) -> None:
        if self._is_gzip is None and self._pending:
            self._is_gzip = False
        if self._is_gzip and self._decompressor is not None:
            tail = self._decompressor.flush()
            if tail:
                self._consume_text(tail)
            if self._fed_any and not (self._saw_eof or self._decompressor.eof):
                raise zlib.error("Truncated gzip stream (missing EOF trailer)")
        if self._pending:
            self._on_line(self._pending)
            self._pending = b""


@asynccontextmanager
async def stream_url_to_spooled_file(
    egress,
    source_id: str,
    url: str,
    *,
    root: Path | None = None,
    timeout: float = 300.0,
    fallback_timeout: float = 120.0,
    chunk_size: int = DEFAULT_CHUNK_BYTES,
    max_memory_bytes: int = DEFAULT_SPOOL_MEMORY_BYTES,
):
    """Stream an HTTP archive into a self-cleaning ``SpooledTemporaryFile`` (or ``BytesIO`` fallback on mocks)."""
    if hasattr(egress, "stream"):
        tmp_dir = (Path(root) / "tmp") if root is not None else None
        if tmp_dir is not None:
            tmp_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.SpooledTemporaryFile(
            max_size=max_memory_bytes, dir=str(tmp_dir) if tmp_dir is not None else None
        ) as spooled:
            max_attempts = 1 + len(ARCHIVE_RETRY_BACKOFFS)
            for attempt in range(max_attempts):
                spooled.seek(0)
                spooled.truncate(0)
                try:
                    async with egress.stream(
                        source_id, url, accept_status=(404,), timeout=timeout, chunk_size=chunk_size
                    ) as (status, _headers, chunks):
                        if status == 404:
                            yield None
                            return
                        got_any = False
                        async for chunk in chunks:
                            got_any = True
                            spooled.write(chunk)
                        if not got_any:
                            yield None
                            return
                    break
                except MarketError as exc:
                    if attempt + 1 < max_attempts and is_retryable_transport_error(exc):
                        await asyncio.sleep(ARCHIVE_RETRY_BACKOFFS[attempt])
                        continue
                    raise
            spooled.seek(0)
            yield spooled
        return
    max_attempts = 1 + len(ARCHIVE_RETRY_BACKOFFS)
    for attempt in range(max_attempts):
        try:
            status, body, _headers = await egress.request(
                source_id, url, accept_status=(404,), timeout=fallback_timeout
            )
            break
        except MarketError as exc:
            if attempt + 1 < max_attempts and is_retryable_transport_error(exc):
                await asyncio.sleep(ARCHIVE_RETRY_BACKOFFS[attempt])
                continue
            raise
    if status == 404 or not body:
        yield None
        return
    yield io.BytesIO(body)


async def stream_url_chunks(
    egress,
    source_id: str,
    url: str,
    on_chunk: Callable[[bytes], Awaitable[None]],
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 180.0,
    fallback_timeout: float = 120.0,
    chunk_size: int = DEFAULT_CHUNK_BYTES,
) -> bool:
    """Stream chunks of ``url`` to ``on_chunk``; returns ``False`` on HTTP 404 or empty body."""
    extra = {"headers": headers} if headers else {}
    if hasattr(egress, "stream"):
        max_attempts = 1 + len(ARCHIVE_RETRY_BACKOFFS)
        for attempt in range(max_attempts):
            got_any = False
            try:
                async with egress.stream(
                    source_id, url, accept_status=(404,), timeout=timeout, chunk_size=chunk_size, **extra
                ) as (status, _headers, chunks):
                    if status == 404:
                        return False
                    async for chunk in chunks:
                        got_any = True
                        await on_chunk(chunk)
                    return got_any
            except MarketError as exc:
                if not got_any and attempt + 1 < max_attempts and is_retryable_transport_error(exc):
                    await asyncio.sleep(ARCHIVE_RETRY_BACKOFFS[attempt])
                    continue
                raise
    max_attempts = 1 + len(ARCHIVE_RETRY_BACKOFFS)
    for attempt in range(max_attempts):
        try:
            status, body, _headers = await egress.request(
                source_id, url, accept_status=(404,), timeout=fallback_timeout, **extra
            )
            break
        except MarketError as exc:
            if attempt + 1 < max_attempts and is_retryable_transport_error(exc):
                await asyncio.sleep(ARCHIVE_RETRY_BACKOFFS[attempt])
                continue
            raise
    if status == 404 or not body:
        return False
    for pos in range(0, len(body), chunk_size):
        await on_chunk(body[pos:pos + chunk_size])
    return True
