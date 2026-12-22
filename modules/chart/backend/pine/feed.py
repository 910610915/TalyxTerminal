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
from bisect import bisect_left
from dataclasses import dataclass
from datetime import UTC

from pynecore.core.plugin.live_provider import LiveProviderConfig, LiveProviderPlugin
from pynecore.core.syminfo import SymInfo
from pynecore.types.ohlcv import OHLCV
from talyx_sdk.atomic import open_shared_read

from modules.chart.backend.pine import history
from modules.chart.backend.pine.symbols import feed_file, forming_file, row_line, split_symbol

__all__ = ["TalyxFeed", "TalyxFeedConfig", "feed_file", "forming_file", "row_line", "split_symbol"]

# Keep up to this many closed secondary bars before the chart's first bar so HTF indicators
# (e.g. 1m requesting 1h/4h/1d/1w EMA/ATR/pivots) warm up instead of being truncated to 0-2 bars.
WARMUP_PRE_BARS = 500
_RETRY_WINERRORS = frozenset({5, 32, 33})  # ACCESS_DENIED/DELETE_PENDING, SHARING_VIOLATION, LOCK_VIOLATION


def _is_transient_share_error(error: OSError) -> bool:
    if isinstance(error, PermissionError):
        return True
    return getattr(error, "winerror", None) in _RETRY_WINERRORS


def _open_shared_retry(path, mode: str = "rb", *, attempts: int = 8, base_delay: float = 0.005):
    for attempt in range(attempts):
        try:
            return open_shared_read(path, mode)
        except OSError as error:
            if not _is_transient_share_error(error) or attempt + 1 >= attempts:
                raise
            time.sleep(base_delay * (attempt + 1))
    raise AssertionError("unreachable")


@dataclass
class TalyxFeedConfig(LiveProviderConfig):
    directory: str = ""
    history_through: int = 0  # close of the chart's last historical bar, ms
    replay: bool = False  # replay mode never leaks future closed or live developing bars
    scope: str = ""  # non-empty isolates historical/replay secondary feeds per window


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
        path = feed_file(self.config.directory, self.symbol, self.timeframe, self.config.scope)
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
            if _is_transient_share_error(error) and (self.offset > 0 or self.closed):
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
        fpath = forming_file(self.config.directory, self.symbol, self.timeframe, self.config.scope)
        raw = b""
        try:
            with _open_shared_retry(fpath, "rb", attempts=6) as stream:
                raw = stream.read().strip()
        except FileNotFoundError:
            raw = b""
        except OSError as error:
            if _is_transient_share_error(error):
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
        if need is not None:
            need(self.symbol, self.timeframe)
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
