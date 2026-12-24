"""Bars of another symbol or timeframe for ``request.security``, handed over by Chart.

PyneCore runs each (symbol, timeframe) a script asks for in a child process with a live
provider plugin. This one (entry point ``pyne.plugin: talyx``) only reads what the Pine worker
wrote: one JSON-lines file per (symbol, timeframe) in the worker's feed directory, its first
row ``["h", path, count]`` (the history file Chart wrote, ``history.py``), then rows
``["c", time, closeTime, open, high, low, close, volume]`` (closed) and ``["f", ...]`` (the
forming bar); a new file (smaller than what was read) is a replace. The worker writes the
whole history before an instance starts, so a child's warmup sees it; afterwards each chart
observation reads the rows known by then (``authoritative_observations``, TALYX's patch).
It never fetches anything itself. In the worker, PyneCore asks it for a context's symbol info
before starting the context's child: that is where the instance asks Chart for the bars and
waits for them (``Instance.need``), for constant and input-chosen symbols alike.
"""
from __future__ import annotations

import json
import math
import os
import sys
import threading
import time
import traceback
from bisect import bisect_left
from dataclasses import dataclass, field
from datetime import UTC
from pathlib import Path

from pynecore.core.plugin.live_provider import LiveProviderConfig, LiveProviderPlugin
from pynecore.core.syminfo import SymInfo
from pynecore.types.ohlcv import OHLCV
from talyx_sdk.atomic import open_shared_read, write_text_atomic

from modules.chart.backend.pine import history
from modules.chart.backend.pine.symbols import (
    crash_file,
    feed_file,
    forming_file,
    is_transient_io_error,
    row_line,
    sec_key,
    split_symbol,
)

__all__ = [
    "TalyxFeed",
    "TalyxFeedConfig",
    "cleanup_child_crashes",
    "feed_file",
    "forming_file",
    "install_security_child_hook",
    "read_child_crash",
    "row_line",
    "run_security_child",
    "split_symbol",
]

# Keep up to this many closed secondary bars before the chart's first bar so HTF indicators
# (e.g. 1m requesting 1h/4h/1d/1w EMA/ATR/pivots) warm up instead of being truncated to 0-2 bars.
WARMUP_PRE_BARS = 500


def _open_shared_retry(path, mode: str = "rb", *, attempts: int = 8, base_delay: float = 0.005):
    for attempt in range(attempts):
        try:
            return open_shared_read(path, mode)
        except OSError as error:
            if not is_transient_io_error(error) or attempt + 1 >= attempts:
                raise
            time.sleep(base_delay * (attempt + 1))
    raise AssertionError("unreachable")


_TRANSIENT_CHILD_ERRORS = (OSError, PermissionError, FileNotFoundError, EOFError, BrokenPipeError, MemoryError)


def _short_frame_location(filename: str | None, lineno: int | None, script_root: Path | None) -> str:
    if not filename:
        return ""
    try:
        top_path = Path(filename).resolve()
        if script_root is not None and top_path.is_relative_to(script_root):
            short_name = top_path.relative_to(script_root).as_posix()
        else:
            short_name = top_path.name
    except OSError:
        short_name = Path(filename).name
    return f" ({short_name}:{lineno})" if lineno else f" ({short_name})"


def _find_script_frame(
    frames: list[traceback.FrameSummary],
    script_path: Path | None,
) -> tuple[traceback.FrameSummary | None, Path | None]:
    if script_path is None:
        return None, None
    try:
        resolved_script = script_path.resolve()
    except OSError:
        return None, None
    script_root = resolved_script.parent if resolved_script.name == "main.py" else None
    for frame in reversed(frames):
        try:
            cand = Path(frame.filename).resolve()
        except OSError:
            continue
        if cand == resolved_script or (script_root is not None and cand.is_relative_to(script_root)):
            return frame, script_root
    return None, script_root


def _classify_child_crash(exc: BaseException, script_path: Path | None) -> tuple[bool, int | None, str]:
    """Return ``(deterministic_script_error, script_line_no, concise_summary)`` for a security child crash."""
    frames = traceback.extract_tb(exc.__traceback__)
    exc_detail = str(exc).strip()
    err_text = f"{type(exc).__name__}: {exc_detail}" if exc_detail else type(exc).__name__
    matched_frame, script_root = _find_script_frame(frames, script_path)
    top_frame = matched_frame or (frames[-1] if frames else None)
    if isinstance(exc, SyntaxError) and exc.filename:
        err_file, err_line = exc.filename, exc.lineno
    else:
        err_file = top_frame.filename if top_frame is not None else None
        err_line = top_frame.lineno if top_frame is not None else None
    summary = f"{err_text}{_short_frame_location(err_file, err_line, script_root)}"[:500]
    line_no = (
        exc.lineno
        if isinstance(exc, SyntaxError) and exc.lineno
        else (matched_frame.lineno if matched_frame is not None else None)
    )
    if (
        isinstance(exc, _TRANSIENT_CHILD_ERRORS)
        or "AcceptedObservationStream" in err_text
        or "Accepted closed secondary history" in err_text
        or "Accepted secondary history" in err_text
    ):
        return False, line_no, summary
    if matched_frame is not None:
        return True, line_no, summary
    if frames and frames[-1].filename.replace("\\", "/").endswith(("/pine/feed.py", "/pine/history.py")):
        return False, line_no, summary
    deterministic = isinstance(exc, (SyntaxError, ImportError, ModuleNotFoundError))
    return deterministic, line_no, summary


def _record_child_crash(args: tuple, exc: BaseException) -> None:
    sec_ids = args[0] if len(args) > 0 and isinstance(args[0], (list, tuple)) else ()
    script_path = Path(args[1]) if len(args) > 1 and isinstance(args[1], (str, Path)) else None
    data_source = args[2] if len(args) > 2 else None
    sync_name = str(args[3]) if len(args) > 3 and args[3] else ""
    cfg = getattr(data_source, "config", None)
    crash_dir = getattr(cfg, "crash_dir", "") or os.environ.get("TALYX_PINE_CRASH_DIR", "")
    crash_token = getattr(cfg, "crash_token", "") or sync_name
    if not crash_dir or not crash_token:
        return
    deterministic, line_no, summary = _classify_child_crash(exc, script_path)
    payload = json.dumps(
        {
            "type": type(exc).__name__,
            "message": str(exc)[:1000],
            "summary": summary,
            "line": line_no,
            "deterministic": deterministic,
        },
        ensure_ascii=False,
    )
    targets = [str(sid) for sid in sec_ids] or ["unknown"]
    for sid in targets:
        try:
            write_text_atomic(crash_file(crash_dir, crash_token, sid), payload, encoding="utf-8")
        except OSError:
            pass


def run_security_child(*args, **kwargs):
    """Picklable security child entrypoint that records per-child crash details before reraising."""
    from pynecore.core import security_process

    orig = getattr(security_process, "_talyx_orig_security_process_main", None)
    if orig is None or orig is run_security_child:
        orig = security_process.security_process_main
    try:
        return orig(*args, **kwargs)
    except BaseException as exc:
        if not (isinstance(exc, SystemExit) and exc.code in (None, 0)):
            _record_child_crash(args, exc)
        raise


def install_security_child_hook() -> None:
    """Install ``run_security_child`` idempotently without recursion under Windows spawn."""
    from pynecore.core import security_process

    if not hasattr(security_process, "_talyx_orig_security_process_main"):
        if security_process.security_process_main is not run_security_child:
            security_process._talyx_orig_security_process_main = security_process.security_process_main  # type: ignore[attr-defined]
    security_process.security_process_main = run_security_child


def _iter_crash_files(base: Path, token: str) -> list[Path]:
    prefix = crash_file(base, token, "x").name.rsplit("__", 1)[0] + "__"
    try:
        return sorted(p for p in base.iterdir() if p.is_file() and p.name.startswith(prefix) and p.suffix == ".json")
    except OSError:
        return []


def read_child_crash(crash_dir: str | Path, token: str, sec_id: str | None) -> dict | None:
    """Read and consume the crash record written by one security child run."""
    base = Path(crash_dir)
    if not token or not base.is_dir():
        return None
    candidates: list[Path] = []
    if sec_id:
        direct = crash_file(base, token, sec_id)
        if direct.is_file():
            candidates.append(direct)
    if not candidates:
        candidates = _iter_crash_files(base, token)
    for path in candidates:
        try:
            with open_shared_read(path, "rb") as stream:
                raw = stream.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw)
        except (OSError, ValueError):
            continue
        finally:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        if isinstance(parsed, dict):
            return parsed
    return None


def cleanup_child_crashes(crash_dir: str | Path, token: str) -> None:
    """Remove any unconsumed crash files belonging to ``token``."""
    base = Path(crash_dir)
    if not token or not base.is_dir():
        return
    for path in _iter_crash_files(base, token):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


@dataclass
class TalyxFeedConfig(LiveProviderConfig):
    directory: str = ""
    history_through: int = 0  # close of the chart's last historical bar, ms
    replay: bool = False  # replay mode never leaks future closed or live developing bars
    scope: str = ""  # non-empty isolates historical/replay secondary feeds per window
    generations: dict[str, int] = field(default_factory=dict)  # sec_key -> pinned immutable generation
    crash_dir: str = ""
    crash_token: str = ""


class TalyxFeed(LiveProviderPlugin[TalyxFeedConfig]):
    Config = TalyxFeedConfig
    feed_timeout_bars = None
    authoritative_observations = True
    history_ends_dataset = False  # no real-time bar follows the history: its last bar is barstate.islast

    def __init__(self, **kwargs):
        kwargs["ohlcv_dir"] = None  # bars stay in memory; nothing is written by the child
        super().__init__(**kwargs)
        self.closed: list[list] = []
        self.history: tuple[str, int] | None = None  # the history file the first rows of ``closed`` come from
        self.forming: list | None = None
        self.offset = 0
        self._file_id: tuple[int, int] | None = None
        self.connected = False
        self.warmup_start: int | None = None  # older rows were never part of this child's run
        self.sent = 0  # closed rows before this index were handed to the child already

    # ── reading the worker's file ──

    def read(self) -> None:
        cfg = self.config
        assert cfg is not None
        sym = self.symbol or ""
        tf = self.timeframe or ""
        key = sec_key(cfg.scope, sym, tf)
        gen = int(cfg.generations.get(key, 0))
        path = feed_file(cfg.directory, sym, tf, cfg.scope, gen=gen)
        prev_sent_time: int | None = None
        try:
            with _open_shared_retry(path, "rb") as stream:
                stat = os.fstat(stream.fileno())
                file_id = (stat.st_dev, stat.st_ino) if stat.st_ino else None
                stream.seek(0, 2)
                replaced = stream.tell() < self.offset or (
                    file_id is not None and self._file_id is not None and file_id != self._file_id
                )
                if replaced:
                    if 0 < self.sent <= len(self.closed):
                        prev_sent_time = self.closed[self.sent - 1][1]
                    self.closed, self.forming, self.offset, self.sent = [], None, 0, 0
                self._file_id = file_id
                stream.seek(self.offset)
                chunk = stream.read()
        except OSError as error:
            if is_transient_io_error(error) and (self.offset > 0 or self.closed):
                sys.stderr.write(f"TalyxFeed transient read conflict for {path.name}: {error}\n")
                return
            raise
        end = chunk.rfind(b"\n") + 1  # a line still being written waits for the next read
        self.offset += end
        for line in chunk[:end].splitlines():
            row = json.loads(line)
            if row[0] == "h":
                self.history = (row[1], row[2])
                self.closed = list(history.read(row[1], row[2]))
            elif row[0] == "c":
                if self.closed and row[1] <= self.closed[-1][1]:
                    continue
                self.closed.append(row)
                if self.forming is not None and self.forming[1] <= row[1]:
                    self.forming = None
            else:
                self.forming = row
        if prev_sent_time is not None:
            while self.sent < len(self.closed) and self.closed[self.sent][1] <= prev_sent_time:
                self.sent += 1
        fpath = forming_file(cfg.directory, sym, tf, cfg.scope, gen=gen)
        raw = b""
        try:
            with _open_shared_retry(fpath, "rb", attempts=6) as stream:
                raw = stream.read().strip()
        except FileNotFoundError:
            raw = b""
        except OSError as error:
            if is_transient_io_error(error):
                # Windows STATUS_DELETE_PENDING / sharing conflict while worker rotates the forming sidecar.
                raw = b""
            else:
                raise
        if raw:
            try:
                row = json.loads(raw)
            except ValueError:
                row = None
            if isinstance(row, list) and len(row) >= 8 and row[0] == "f":
                if not self.closed or row[1] > self.closed[-1][1]:
                    self.forming = row
                else:
                    self.forming = None
        elif self.forming is not None and self.closed and self.forming[1] <= self.closed[-1][1]:
            self.forming = None

    @staticmethod
    def candle(row: list, closed: bool) -> OHLCV:
        _kind, time, _close_time, open_, high, low, close, volume = row
        return OHLCV(time, open_, high, low, close, math.nan if volume is None else volume, None, closed)

    # ── what the security child asks ──

    def observation_time_ms(self) -> int:
        return self.config.history_through

    def read_security_observation(self, target_time, round_tick):
        """Rows known at the chart's observation instant ``round_tick``: bars closed by then and
        not handed over yet (the child keeps what it was given), and the forming bar while the
        chart is live. The chart asks once per bar, so this stays proportional to what is new."""
        cutoff = int(round_tick) if round_tick else self.config.history_through
        replay = bool(self.config.replay)
        historical = cutoff <= self.config.history_through
        if not historical:  # live updates append to the file; read before checking closeTime <= cutoff
            self.read()
        start = self.warmup_start
        closed = []
        while self.sent < len(self.closed) and self.closed[self.sent][2] <= cutoff:
            row = self.closed[self.sent]
            self.sent += 1
            if start is None or start <= row[1]:
                closed.append(self.candle(row, True))
        developing = None
        if replay:
            # Replay never exposes a future closed HTF bar or live market forming bar as developing.
            return closed, None, historical
        if not historical:
            following = self.closed[self.sent] if self.sent < len(self.closed) else None  # closes after cutoff
            open_now = following if following is not None and following[1] < cutoff else None
            if open_now is None and self.forming is not None and self.forming[1] < cutoff:
                open_now = self.forming
            developing = self.candle(open_now, False) if open_now is not None else None
        elif self.forming is not None and self.forming[1] <= target_time:
            # Lookahead-on targets the containing period. At the end of the dataset only
            # the latest accepted observation of that period is available.
            developing = self.candle(self.forming, False)
        return closed, developing, historical

    def download_ohlcv(self, time_from, time_to, on_progress=None, limit=None, with_extra=False):
        self.read()
        start = int(time_from.replace(tzinfo=UTC).timestamp() * 1000)
        end = int(time_to.replace(tzinfo=UTC).timestamp() * 1000)
        # Retain up to WARMUP_PRE_BARS closed bars prior to the chart's first bar so HTF
        # request.security() calls on short LTF windows (e.g. 1m querying 1h/4h/1d/1w) keep warmup history.
        opens = [row[1] for row in self.closed]
        first_in_window = bisect_left(opens, start)
        pre_start = max(0, first_in_window - WARMUP_PRE_BARS)
        effective_start = self.closed[pre_start][1] if pre_start < len(self.closed) else start
        self.warmup_start = effective_start if self.warmup_start is None else min(self.warmup_start, effective_start)
        rows = [index for index in range(pre_start, len(self.closed)) if self.closed[index][2] <= end]
        self.save_ohlcv_data([self.candle(self.closed[index], True) for index in rows])
        if rows:
            self.sent = max(self.sent, rows[-1] + 1)

    def update_symbol_info(self) -> SymInfo:
        need = getattr(threading.current_thread(), "need", None)  # in the worker: an instance's thread
        sym = self.symbol or ""
        tf = self.timeframe or ""
        if need is not None:
            gen = need(sym, tf)
            if isinstance(gen, int) and gen > 0 and self.config is not None:
                self.config.generations[sec_key(self.config.scope, sym, tf)] = gen
        prefix, ticker = split_symbol(self.symbol.split("\x1f", 1)[0])
        self.syminfo = SymInfo(prefix=prefix, ticker=ticker, description=ticker, period=self.timeframe,
                               currency="", basecurrency=None, type="crypto", mintick=1e-8, pricescale=100_000_000,
                               pointvalue=1, mincontract=1, opening_hours=[], session_starts=[], session_ends=[],
                               timezone="UTC")
        return self.syminfo

    def get_list_of_symbols(self, *args, **kwargs):
        return [self.symbol]

    @classmethod
    def to_tradingview_timeframe(cls, timeframe):
        return timeframe

    @classmethod
    def to_exchange_timeframe(cls, timeframe):
        return timeframe

    # ── the live loop is driven by observations, not by this stream ──

    async def connect(self):
        self.connected = True

    async def disconnect(self):
        self.connected = False

    @property
    def is_connected(self):
        return self.connected

    async def watch_ohlcv(self, symbol, timeframe):
        raise NotImplementedError("TALYX secondary bars arrive per chart observation")

    async def backfill_closed_bars(self, symbol, timeframe, since_ms):
        self.read()
        if self.config.replay:
            cutoff = self.config.history_through
            return [
                self.candle(row, True)
                for row in self.closed
                if row[1] > since_ms and row[2] <= cutoff
            ]
        return [self.candle(row, True) for row in self.closed if row[1] > since_ms]
