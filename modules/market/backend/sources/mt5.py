"""MetaTrader 5 local terminal data source (``mt5``).

Connects to an already-running MetaTrader 5 terminal via an isolated child process
(``mt5_worker.py``) so C-extension IPC never blocks Market's event loop. Never starts
MT5 silently: when the configured terminal is not running, returns ``local_program_off``
with a ``remedy`` pointing to ``market.launch_source``.

Key invariants:
- ``mt5:<server>:<symbol>`` v2 identity (``venueId = f"mt5:{server}"``, exact broker case in
  ``displaySymbol`` and ``nativeId``).
- Server timezone inference filters trailing Friday ``tick_volume <= 5`` ghost bars (e.g.
  MetaQuotes-Demo's Friday 23:00 1-tick bar on US/EU DST mismatch weeks) and falls back to
  an explicit preset rule selector when uninferrable.
- ``maxbars`` limit: pages strictly below ``maxbars`` and reports out-of-range 1-bar/empty
  returns as ``unavailable`` with an explanatory reason rather than ``source_has_none``.
- Offline cache stores discovered terminals, active server/account, ``maxbars``, and every
  symbol's ``CfdExecutionMaterial`` so UI, terms, and Quant backtests work when MT5 is closed.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sys
from collections import Counter, defaultdict, deque
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
from talyx_sdk.i18n import mark, t
from talyx_sdk.jobs import spawn

from vocabulary.identity import timeframe_nanoseconds

from .. import bar_gaps, bars, calendars
from ..common import DAY_NS, NS, MarketError, iso_of_ns, now_ns
from ..routing import in_worker
from ..store import DocumentStore
from .base import History, Source, Target, coverage, row
from .mt5_worker import discover_terminals, find_running_terminal_pid, is_portable_terminal
from .quotes import make_quote

TICK_FLAG_LAST = 0x08
TICK_FLAG_VOLUME = 0x10
TICK_FLAG_BUY = 0x20
TICK_FLAG_SELL = 0x40


def parse_mt5_trade_ticks(res: dict[str, Any], rule: str, start: int, stop: int) -> dict[str, np.ndarray]:
    """Convert MT5 ``COPY_TICKS_TRADE`` worker reply into ``{time, price, size, side}`` arrays."""
    t_msc = res.get("time_msc") or []
    if not t_msc:
        return {}
    server_ms = np.asarray(t_msc, dtype=np.int64)
    times = server_to_utc_ns_array(server_ms, rule)
    prices = np.asarray(res.get("last") or [], dtype=np.float64)
    sizes = np.asarray(res.get("volume") or [], dtype=np.float64)
    flags = np.asarray(res.get("flags") or [], dtype=np.int32)
    buy_mask = (flags & TICK_FLAG_BUY) != 0
    sell_mask = (flags & TICK_FLAG_SELL) != 0
    sides = np.where(buy_mask & ~sell_mask, 1, np.where(sell_mask & ~buy_mask, -1, 0)).astype(np.int8)
    mask = (times >= start) & (times < stop) & (prices > 0) & (sizes > 0)
    if not mask.any():
        return {}
    cols = {
        "time": times[mask],
        "price": prices[mask],
        "size": sizes[mask],
        "side": sides[mask],
    }
    order = np.argsort(cols["time"], kind="mergesort")
    return {k: v[order] for k, v in cols.items()}

logger = logging.getLogger(__name__)
MS = 1_000_000
_NY = ZoneInfo("America/New_York")
_ATHENS = ZoneInfo("Europe/Athens")
_TIMEFRAMES = ("1m", "5m", "15m", "30m", "1h", "4h", "1d")
MT5_HISTORY_PAGE_BARS = 2_000
MT5_CHUNK_BARS = 1_000
_LIVE_OPS = frozenset({"rates_last", "ticks_last", "ticks_from"})
_CLOSED = object()

# Preset timezone rules selectable when auto-inference is ambiguous.
TZ_CHOICES = ("auto", "eu", "ny17", "utc", *(f"fixed:{h}" for h in range(-12, 15)))


def _rule_label(rule: str | None) -> str | None:
    if not rule:
        return None
    if rule == "ny17":
        return t("UTC+2, +3 in summer — New York close")
    if rule == "eu":
        return t("UTC+2, +3 in summer — European dates")
    if rule == "utc" or rule == "fixed:0":
        return "UTC"
    if rule.startswith("fixed:"):
        hours = int(rule.split(":", 1)[1])
        sign = "+" if hours > 0 else "−"
        return "UTC" if hours == 0 else f"UTC{sign}{abs(hours)}"
    return rule


_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=UTC)
_EPOCH_NAIVE = datetime(1970, 1, 1)


def _dt_to_epoch_sec(dt: datetime) -> int:
    return int((dt - _EPOCH_UTC).total_seconds())


def server_to_utc_sec(server_sec: int, rule: str) -> int:
    """Convert MT5 server-time epoch seconds (packed as fake UTC) to real UTC epoch seconds."""
    if rule == "utc" or rule == "fixed:0":
        return int(server_sec)
    if rule.startswith("fixed:"):
        hours = int(rule.split(":", 1)[1])
        return int(server_sec) - hours * 3600
    naive = _EPOCH_NAIVE + timedelta(seconds=int(server_sec))
    if rule == "eu":
        return _dt_to_epoch_sec(naive.replace(tzinfo=_ATHENS).astimezone(UTC))
    if rule == "ny17":
        # NY 17:00 == Server 00:00 (next calendar day) => server wall clock is NY + 7h.
        ny_wall = naive - timedelta(hours=7)
        return _dt_to_epoch_sec(ny_wall.replace(tzinfo=_NY).astimezone(UTC))
    raise MarketError("invalid_input", t("Unknown MT5 timezone rule {rule}", rule=rule), source_id="mt5")


def utc_to_server_sec(utc_sec: int, rule: str) -> int:
    """Convert real UTC epoch seconds to MT5 server-time epoch seconds (packed as fake UTC)."""
    if rule == "utc" or rule == "fixed:0":
        return int(utc_sec)
    if rule.startswith("fixed:"):
        hours = int(rule.split(":", 1)[1])
        return int(utc_sec) + hours * 3600
    dt_utc = _EPOCH_UTC + timedelta(seconds=int(utc_sec))
    if rule == "eu":
        local = dt_utc.astimezone(_ATHENS).replace(tzinfo=UTC)
        return _dt_to_epoch_sec(local)
    if rule == "ny17":
        ny = dt_utc.astimezone(_NY).replace(tzinfo=None) + timedelta(hours=7)
        return _dt_to_epoch_sec(ny.replace(tzinfo=UTC))
    raise MarketError("invalid_input", t("Unknown MT5 timezone rule {rule}", rule=rule), source_id="mt5")


def server_to_utc_ns_array(server_ms: np.ndarray, rule: str) -> np.ndarray:
    """Vectorized conversion of MT5 server epoch milliseconds to real UTC epoch nanoseconds."""
    if len(server_ms) == 0:
        return np.empty(0, dtype=np.int64)
    if rule == "utc" or rule == "fixed:0":
        return server_ms.astype(np.int64) * MS
    if rule.startswith("fixed:"):
        hours = int(rule.split(":", 1)[1])
        return (server_ms.astype(np.int64) - hours * 3600 * 1000) * MS
    secs = server_ms // 1000
    rem_ms = server_ms % 1000
    # Convert unique hours (tiny array compared to millions of ticks!) then map back.
    hours_bucket = secs // 3600
    unique_hours, inverse = np.unique(hours_bucket, return_inverse=True)
    utc_hours = np.asarray([server_to_utc_sec(int(h) * 3600, rule) for h in unique_hours], dtype=np.int64)
    in_hour = secs - hours_bucket * 3600
    real_secs = utc_hours[inverse] + in_hour
    return real_secs * NS + rem_ms * MS


def infer_server_timezone(
    h1_rows: list[list[float]],
    *,
    ghost_max_volume: float = 5.0,
    now_utc_sec: int | None = None,
) -> dict[str, Any]:
    """Infer MT5 broker server timezone rule from H1 bars, filtering Friday trailing low-volume ghost bars.

    Excludes an in-progress Friday (today or incomplete latest Friday < 22h) and short holiday Fridays
    (< 18h) when enough full Fridays remain so mid-session Friday checks still infer reliably.
    Returns ``{"rule": str | None, "inferred": bool, "candidates": list[str], "fridays": int}``.
    When multiple rules tie (e.g. insufficient seasonal diversity) or no rule matches cleanly,
    ``rule`` is None and ``inferred`` is False so the UI prompts the user with the preset selector.
    """
    if not h1_rows:
        return {"rule": None, "inferred": False, "candidates": [], "fridays": 0}
    max_ts = max(int(item[0]) for item in h1_rows)
    latest_day = datetime.fromtimestamp(max_ts, tz=UTC).date().isoformat()
    today_utc = datetime.fromtimestamp(
        int(now_utc_sec if now_utc_sec is not None else now_ns() // NS), tz=UTC
    ).date().isoformat()

    # Group H1 bars by server Friday date (weekday == 4) after filtering low-volume ghost bars.
    by_friday: dict[str, list[tuple[int, float]]] = defaultdict(list)
    for item in h1_rows:
        ts_sec = int(item[0])
        tick_vol = float(item[5]) if len(item) > 5 else 0.0
        dt = datetime.fromtimestamp(ts_sec, tz=UTC)
        if dt.weekday() == 4:  # Friday in server time
            by_friday[dt.date().isoformat()].append((ts_sec, tick_vol))

    full_fridays: list[tuple[str, list[tuple[int, float]]]] = []
    short_fridays: list[tuple[str, list[tuple[int, float]]]] = []
    for day_str, day_bars in by_friday.items():
        day_bars.sort(key=lambda pair: pair[0])
        # Exclude an unclosed in-progress Friday (current day or truncated latest Friday < 22 bars).
        if day_str == latest_day and (len(day_bars) < 22 or day_str >= today_utc):
            continue
        if len(day_bars) >= 18:
            full_fridays.append((day_str, day_bars))
        else:
            short_fridays.append((day_str, day_bars))

    selected_fridays = full_fridays if len(full_fridays) >= 4 else (full_fridays + short_fridays)
    friday_closes: list[int] = []
    for _day_str, day_bars in selected_fridays:
        # Drop trailing ghost bars (e.g. Friday 23:00 tick_volume=1 on US/EU DST mismatch weeks).
        real_bars = list(day_bars)
        while real_bars and real_bars[-1][1] <= ghost_max_volume and len(real_bars) > 1:
            real_bars.pop()
        if real_bars:
            friday_closes.append(real_bars[-1][0] + 3600)

    if len(friday_closes) < 4:
        return {"rule": None, "inferred": False, "candidates": [], "fridays": len(friday_closes)}

    candidates = ("eu", "ny17", "utc", "fixed:2", "fixed:3", "fixed:1", "fixed:-5")
    scores: dict[str, float] = {}
    for rule in candidates:
        hits = 0
        for close_sec in friday_closes:
            utc_sec = server_to_utc_sec(close_sec, rule)
            ny_dt = datetime.fromtimestamp(utc_sec, tz=UTC).astimezone(_NY)
            # Standard FX Friday close is 17:00 NY (16:55..17:05).
            if ny_dt.weekday() == 4 and ny_dt.hour == 17 and ny_dt.minute == 0:
                hits += 1
        scores[rule] = hits / len(friday_closes)

    best_score = max(scores.values())
    if best_score < 0.85:
        return {"rule": None, "inferred": False, "candidates": [], "fridays": len(friday_closes)}
    winners = [rule for rule, sc in scores.items() if sc >= best_score - 1e-9]
    if len(winners) == 1:
        return {"rule": winners[0], "inferred": True, "candidates": winners, "fridays": len(friday_closes)}
    # Ambiguous tie (e.g., eu vs ny17 when no mismatch week was observed) -> prompt user to pick.
    return {"rule": None, "inferred": False, "candidates": winners, "fridays": len(friday_closes)}


def calendar_spec_for_rule(rule: str) -> tuple[str, str | None]:
    """Return ``(timezone, day_start)`` for registering an MT5 server calendar."""
    if rule == "eu":
        return "Europe/Athens", None
    if rule == "ny17":
        return "America/New_York", "17:00"
    if rule == "utc" or rule == "fixed:0":
        return "UTC", None
    if rule.startswith("fixed:"):
        hours = int(rule.split(":", 1)[1])
        # POSIX Etc/GMT sign is inverted: UTC+2 == Etc/GMT-2.
        sign = "-" if hours > 0 else "+"
        return f"Etc/GMT{sign}{abs(hours)}", None
    return "America/New_York", "17:00"


def infer_asset_class(name: str, path: str) -> str:
    low_path = path.lower()
    upper_name = name.upper()
    if any(tok in low_path for tok in ("metal", "gold", "silver")) or upper_name.startswith(("XAU", "XAG", "XPT", "XPD")):
        return "precious_metal"
    if any(tok in low_path for tok in ("crypto", "coin", "btc", "eth")) or upper_name.startswith(("BTC", "ETH")):
        return "crypto"
    if any(tok in low_path for tok in ("indic", "index", "cfd\\ind")):
        return "index"
    if any(tok in low_path for tok in ("energ", "oil", "commod", "agric")):
        return "commodity"
    if any(tok in low_path for tok in ("stock", "equit", "share")):
        return "equity"
    return "fx"


def symbol_to_cfd_material(
    raw: dict[str, Any],
    observed_at: str,
    *,
    timezone: str | None = None,
    day_start: str | None = None,
    account_currency: str | None = None,
) -> dict[str, Any]:
    """Convert raw MT5 symbol info dict into ``CfdExecutionMaterial`` wire dict."""
    def _dec(val: float | int) -> str:
        return np.format_float_positional(float(val), trim="-")

    digits = int(raw.get("digits") or 0)
    point = float(raw.get("point") or (10.0 ** -digits if digits else 0.01))
    tick_size = float(raw.get("tickSize") or point)
    chart_mode = "last" if int(raw.get("chartMode") or 0) == 1 else "bid"
    tick_value_ccy = raw.get("tickValueCurrency") or account_currency or None
    return {
        "contractSize": _dec(raw.get("contractSize") or 1.0),
        "point": _dec(point),
        "digits": digits,
        "tickSize": _dec(tick_size),
        "tickValue": _dec(raw["tickValue"]) if raw.get("tickValue") else None,
        "tickValueCurrency": str(tick_value_ccy) if tick_value_ccy else None,
        "volumeMin": _dec(raw.get("volumeMin") or 0.01),
        "volumeStep": _dec(raw.get("volumeStep") or 0.01),
        "volumeMax": _dec(raw.get("volumeMax") or 100.0),
        "currencyBase": raw.get("currencyBase") or None,
        "currencyProfit": raw.get("currencyProfit") or None,
        "currencyMargin": raw.get("currencyMargin") or None,
        "calcMode": int(raw.get("calcMode") or 0),
        "swapMode": int(raw.get("swapMode") or 0),
        "swapLong": _dec(raw.get("swapLong") or 0.0),
        "swapShort": _dec(raw.get("swapShort") or 0.0),
        "swapRollover3Days": int(raw.get("swapRollover3Days") if raw.get("swapRollover3Days") is not None else 3),
        "marginRate": None,
        "marginRates": None,
        "marginInitial": _dec(raw["marginInitial"]) if raw.get("marginInitial") else None,
        "marginMaintenance": _dec(raw["marginMaintenance"]) if raw.get("marginMaintenance") else None,
        "spread": int(raw.get("spread") or 0),
        "spreadFloat": bool(raw.get("spreadFloat", True)),
        "stopsLevel": int(raw.get("stopsLevel") or 0),
        "chartMode": chart_mode,
        "tradeMode": int(raw.get("tradeMode") or 0),
        "timezone": timezone,
        "dayStart": day_start,
        "observedAt": observed_at,
    }


def _maxbars_horizon_ns(now: int, maxbars: int, step: int, rule: str, *, skip_weekends: bool = True) -> int:
    """Earliest UTC ns still within MT5's ``maxbars`` window, skipping closed weekends for 24/5 symbols."""
    if not skip_weekends or maxbars <= 0 or step <= 0:
        return max(0, now - maxbars * step)
    srv_now = max(0, utc_to_server_sec(max(now, 0) // NS, rule))
    dt_srv = _EPOCH_UTC + timedelta(seconds=srv_now)
    wd = dt_srv.weekday()
    week_start = srv_now - (wd * 86400 + dt_srv.hour * 3600 + dt_srv.minute * 60 + dt_srv.second)
    trading_week_sec = 5 * 86400
    in_week = trading_week_sec if wd >= 5 else (srv_now - week_start)
    need_sec = (maxbars * step) // NS
    if need_sec <= in_week:
        srv_horizon = week_start + (in_week - need_sec)
    else:
        rem = need_sec - in_week
        full_weeks, tail = divmod(rem, trading_week_sec)
        if tail == 0:
            srv_horizon = week_start - full_weeks * 7 * 86400
        else:
            srv_horizon = week_start - (full_weeks + 1) * 7 * 86400 + (trading_week_sec - tail)
    srv_horizon = max(0, srv_horizon)
    return max(0, server_to_utc_sec(srv_horizon, rule) * NS)


def _is_weekend_window(start: int, stop: int, rule: str) -> bool:
    """True when ``[start, stop)`` falls completely within a single server-time weekend (Sat 00:00..Sun 24:00)."""
    if stop <= start or (stop - start) > 2 * DAY_NS:
        return False
    srv_start = utc_to_server_sec(max(start, 0) // NS, rule)
    srv_end = utc_to_server_sec(max(stop - 1, 0) // NS, rule)
    dt_s = _EPOCH_UTC + timedelta(seconds=srv_start)
    dt_e = _EPOCH_UTC + timedelta(seconds=srv_end)
    if dt_s.weekday() < 5 or dt_e.weekday() < 5:
        return False
    rem_weekend = (7 - dt_s.weekday()) * 86400 - (dt_s.hour * 3600 + dt_s.minute * 60 + dt_s.second)
    return (srv_end - srv_start) < rem_weekend


def _translate_worker_message(message: str | None) -> str:
    if not message or message == "mt5_not_running":
        return t("MetaTrader 5 isn't running. Open it in Sources to load broker symbols.")
    if message == "mt5_not_found":
        return t("MetaTrader 5 installation was not found")
    if message == "mt5_not_logged_in":
        return t("MetaTrader 5 is not logged in to a trading account")
    if message.startswith("mt5_initialize_failed:"):
        detail = message.split(":", 1)[1].strip()
        return t("Could not connect to MetaTrader 5 ({detail})", detail=detail)
    return message


def _off_error(message: str | None = None) -> MarketError:
    raw_code = message if message in ("mt5_not_running", "mt5_not_found") else None
    return MarketError(
        "local_program_off",
        _translate_worker_message(message),
        source_id="mt5",
        details={
            "reason": "local_program_off",
            "program": "MetaTrader 5",
            **({"rawCode": raw_code} if raw_code else {}),
        },
        remedy={"label": t("Start MT5"), "action": "market.launch_source", "input": {"source": "mt5"}},
    )


def _disconnected_error() -> MarketError:
    return MarketError(
        "source_unavailable",
        t("MetaTrader 5 lost connection to the broker server"),
        source_id="mt5",
        details={"reason": "broker_disconnected"},
    )


class _PriorityGate:
    """Exclusive async gate that lets live RPCs jump ahead of queued history RPCs without starving history."""

    def __init__(self, *, max_high_streak: int = 8):
        self._locked = False
        self._high: deque[asyncio.Future[None]] = deque()
        self._normal: deque[asyncio.Future[None]] = deque()
        self._high_streak = 0
        self._max_high_streak = max_high_streak

    async def acquire(self, *, high: bool = False) -> None:
        if not self._locked and not self._high and not self._normal:
            self._locked = True
            self._high_streak = 1 if high else 0
            return
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[None] = loop.create_future()
        queue = self._high if high else self._normal
        queue.append(fut)
        try:
            await fut
        except BaseException:
            if fut.done() and not fut.cancelled():
                self.release()
            else:
                with contextlib.suppress(ValueError):
                    queue.remove(fut)
            raise

    def release(self) -> None:
        while self._high and self._high[0].done():
            self._high.popleft()
        while self._normal and self._normal[0].done():
            self._normal.popleft()
        pick_high = bool(self._high) and (not self._normal or self._high_streak < self._max_high_streak)
        if pick_high:
            fut = self._high.popleft()
            self._high_streak += 1
            fut.set_result(None)
        elif self._normal:
            fut = self._normal.popleft()
            self._high_streak = 0
            fut.set_result(None)
        elif self._high:
            fut = self._high.popleft()
            self._high_streak = 1
            fut.set_result(None)
        else:
            self._locked = False
            self._high_streak = 0

    @contextlib.asynccontextmanager
    async def hold(self, *, high: bool = False):
        await self.acquire(high=high)
        try:
            yield
        finally:
            self.release()


class _WorkerClient:
    """Async JSON-RPC client owning one ``mt5_worker.py`` subprocess."""

    def __init__(self, *, default_timeout: float = 60.0):
        self._proc: asyncio.subprocess.Process | None = None
        self._job = None
        self._gate = _PriorityGate()
        self._seq = 0
        self._default_timeout = float(default_timeout)
        self._stderr_task: asyncio.Task[None] | None = None
        self._stderr_tail: deque[str] = deque(maxlen=64)
        self._dirty = False

    async def _drain_stderr(self, proc: asyncio.subprocess.Process) -> None:
        stream = proc.stderr
        if stream is None:
            return
        try:
            while True:
                raw = await stream.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").rstrip()
                if line:
                    self._stderr_tail.append(line)
                    logger.debug("mt5_worker stderr: %s", line)
        except asyncio.CancelledError:
            raise
        except (OSError, ValueError) as exc:
            logger.debug("mt5_worker stderr reader stopped: %s", exc)

    async def _cancel_stderr(self, task: asyncio.Task[None] | None) -> None:
        if task is None:
            return
        if not task.done():
            task.cancel()
        try:
            await task
        except (asyncio.CancelledError, OSError, ValueError):
            pass

    async def _reset_proc(self) -> None:
        proc = self._proc
        job = self._job
        stderr_task = self._stderr_task
        self._proc = None
        self._job = None
        self._stderr_task = None
        self._dirty = False
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except TimeoutError:
                    pass
            except (OSError, RuntimeError):
                pass
        await self._cancel_stderr(stderr_task)
        if job is not None:
            job.close()

    async def _ensure_proc(self) -> asyncio.subprocess.Process:
        if self._proc is not None and self._proc.returncode is None:
            return self._proc
        await self._reset_proc()
        self._stderr_tail.clear()
        worker_module = "modules.market.backend.sources.mt5_worker"
        env = dict(os.environ)
        proc, job = await spawn(
            [sys.executable, "-u", "-m", worker_module],
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=64 * 1024 * 1024,
            env=env,
        )
        self._proc = proc
        self._job = job
        self._stderr_task = asyncio.create_task(self._drain_stderr(proc))
        return proc

    async def call(self, op: str, *, timeout: float | None = None, **params) -> dict[str, Any]:
        eff_timeout = (
            float(timeout)
            if timeout is not None
            else (min(15.0, self._default_timeout) if op == "ticks_last" else self._default_timeout)
        )
        async with self._gate.hold(high=op in _LIVE_OPS):
            if self._dirty:
                await self._reset_proc()
            proc = await self._ensure_proc()
            self._seq += 1
            req_id = self._seq
            payload = (json.dumps({"id": req_id, "op": op, **params}, separators=(",", ":")) + "\n").encode("utf-8")
            assert proc.stdin is not None and proc.stdout is not None
            self._dirty = True
            proc.stdin.write(payload)
            await proc.stdin.drain()
            self._dirty = False

            loop = asyncio.get_running_loop()
            deadline = loop.time() + eff_timeout
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    await self._reset_proc()
                    raise MarketError("source_unavailable", t("MetaTrader 5 request timed out"), source_id="mt5")
                try:
                    line = await asyncio.wait_for(proc.stdout.readline(), timeout=remaining)
                except TimeoutError:
                    await self._reset_proc()
                    raise MarketError("source_unavailable", t("MetaTrader 5 request timed out"), source_id="mt5") from None
                if not line:
                    stderr_task = self._stderr_task
                    if stderr_task is not None and not stderr_task.done():
                        try:
                            await asyncio.wait_for(asyncio.shield(stderr_task), timeout=0.5)
                        except (TimeoutError, asyncio.CancelledError):
                            pass
                    err_text = "\n".join(self._stderr_tail).strip()
                    await self._reset_proc()
                    raise MarketError(
                        "source_unavailable",
                        t("MetaTrader 5 worker exited unexpectedly: {err}", err=err_text[-200:]),
                        source_id="mt5",
                    )
                try:
                    reply = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    await self._reset_proc()
                    raise MarketError(
                        "source_unavailable",
                        t("MetaTrader 5 worker returned malformed response: {err}", err=str(exc)[:120]),
                        source_id="mt5",
                    ) from exc
                reply_id = reply.get("id")
                if isinstance(reply_id, int) and reply_id < req_id:
                    logger.debug("Discarding stale MT5 worker reply id=%s (expected %s)", reply_id, req_id)
                    continue
                if reply_id != req_id:
                    await self._reset_proc()
                    raise MarketError(
                        "source_unavailable",
                        t("MetaTrader 5 worker protocol mismatch"),
                        source_id="mt5",
                    )
                break

            if not reply.get("ok"):
                code = reply.get("code") or "source_unavailable"
                raw_msg = reply.get("message")
                if code == "local_program_off":
                    raise _off_error(raw_msg)
                msg = _translate_worker_message(raw_msg) if raw_msg else t("MetaTrader 5 request failed")
                raise MarketError(code, msg, source_id="mt5")
            return reply["result"]

    async def close(self) -> None:
        async with self._gate.hold(high=True):
            proc = self._proc
            job = self._job
            stderr_task = self._stderr_task
            self._proc = None
            self._job = None
            self._stderr_task = None
            self._dirty = False
            if proc is not None and proc.returncode is None:
                try:
                    assert proc.stdin is not None
                    proc.stdin.write(b'{"id":0,"op":"shutdown"}\n')
                    await proc.stdin.drain()
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except (TimeoutError, OSError, RuntimeError) as exc:
                    logger.debug("Graceful MT5 worker shutdown failed: %s", exc)
                    try:
                        proc.terminate()
                    except ProcessLookupError:
                        logger.debug("MT5 worker already exited before terminate")
                    else:
                        try:
                            await asyncio.wait_for(proc.wait(), timeout=2.0)
                        except TimeoutError:
                            try:
                                proc.kill()
                            except ProcessLookupError:
                                logger.debug("MT5 worker already exited before kill")
                            else:
                                try:
                                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                                except TimeoutError:
                                    pass
                        except (OSError, RuntimeError):
                            pass
            await self._cancel_stderr(stderr_task)
            if job is not None:
                job.close()


class _Mt5QuotePoller:
    """Single batched ``ticks_last`` poller shared by all live MT5 quote subscriptions."""

    def __init__(self, source: Mt5Source):
        self.source = source
        self._subscribers: dict[str, set[asyncio.Queue]] = {}
        self._rules: dict[str, str] = {}
        self._subscribed_queues: set[asyncio.Queue] = set()
        self._last_msc: dict[str, int] = {}
        self._task: asyncio.Task | None = None
        self._closed = False

    def subscribe(self, symbol: str, rule: str) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue()
        self._closed = False
        self._subscribers.setdefault(symbol, set()).add(queue)
        self._rules[symbol] = rule
        if self._task is None or self._task.done():
            self._task = asyncio.ensure_future(self._poll())
        return queue

    def unsubscribe(self, symbol: str, queue: asyncio.Queue) -> None:
        self._subscribed_queues.discard(queue)
        listeners = self._subscribers.get(symbol)
        if listeners is not None:
            listeners.discard(queue)
            if not listeners:
                self._subscribers.pop(symbol, None)
                self._rules.pop(symbol, None)
                self._last_msc.pop(symbol, None)
        if not self._subscribers and self._task is not None and not self._task.done():
            self._task.cancel()
            self._task = None

    def _broadcast_all(self, event: dict) -> None:
        for listeners in tuple(self._subscribers.values()):
            for queue in tuple(listeners):
                queue.put_nowait(event)

    async def _poll(self) -> None:
        # Let sibling Feeds attached in the same quotes.open() batch register before the first IPC call.
        await asyncio.sleep(0)
        degraded = False
        while self._subscribers and not self._closed:
            path = self.source._resolved_terminal_path()
            if not path:
                err = _off_error("mt5_not_found")
                if not degraded:
                    degraded = True
                    self._subscribed_queues.clear()
                    self._broadcast_all({"type": "gap", "problem": err.problem()})
                await asyncio.sleep(min(2.0, max(self.source.poll_seconds * 20, 0.02)))
                continue
            symbols = sorted(self._subscribers)
            try:
                res = await self.source.worker.call("ticks_last", path=path, symbols=symbols)
            except MarketError as exc:
                self.source._connected_path = None
                degraded = True
                self._subscribed_queues.clear()
                self._broadcast_all({"type": "gap", "problem": exc.problem()})
                await asyncio.sleep(min(2.0, max(self.source.poll_seconds * 20, 0.02)))
                continue
            if res.get("connected") is False:
                if not degraded:
                    degraded = True
                    self._subscribed_queues.clear()
                    self._broadcast_all({"type": "gap", "problem": _disconnected_error().problem()})
                await asyncio.sleep(min(2.0, max(self.source.poll_seconds * 10, 0.02)))
                continue
            degraded = False
            for listeners in tuple(self._subscribers.values()):
                for queue in tuple(listeners):
                    if queue not in self._subscribed_queues:
                        self._subscribed_queues.add(queue)
                        queue.put_nowait({"type": "subscribed", "mode": "live"})
            ticks = res.get("ticks") or {}
            for sym in symbols:
                tick = ticks.get(sym)
                if tick is None:
                    continue
                msc = int(tick["time_msc"])
                if self._last_msc.get(sym) == msc:
                    continue
                self._last_msc[sym] = msc
                rule = self._rules.get(sym, "ny17")
                ts_ns = int(server_to_utc_ns_array(np.asarray([msc], dtype=np.int64), rule)[0])
                bid, ask = float(tick["bid"]), float(tick["ask"])
                last_px = float(tick["last"]) if tick.get("last") else 0.0
                price = last_px if last_px > 0 else bid if bid > 0 else ask
                ts_s = str(ts_ns)
                event = {
                    "type": "ticker",
                    "quote": make_quote(
                        price=price,
                        last=last_px if last_px > 0 else None,
                        bid=bid if bid > 0 else None,
                        ask=ask if ask > 0 else None,
                        as_of=ts_ns,
                        field_as_of={"price": ts_s, **({"bid": ts_s} if bid > 0 else {}),
                                     **({"ask": ts_s} if ask > 0 else {})},
                        delayed=False,
                    ),
                }
                for queue in tuple(self._subscribers.get(sym, ())):
                    queue.put_nowait(event)
            await asyncio.sleep(self.source.poll_seconds)

    async def close(self) -> None:
        self._closed = True
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
        for listeners in tuple(self._subscribers.values()):
            for queue in tuple(listeners):
                queue.put_nowait(_CLOSED)
        self._subscribers.clear()
        self._rules.clear()
        self._subscribed_queues.clear()
        self._last_msc.clear()


class Mt5Source(Source):
    """Local MetaTrader 5 source (subprocess IPC, server timezone inference, bars + ticks)."""

    id = "mt5"
    descriptor = {
        "name": "MetaTrader 5",
        "sourceIds": ["mt5"],
        "kinds": ["listings", "bars", "quotes", "trades"],
        "assetClasses": ["fx", "precious_metal", "index", "commodity", "crypto", "equity"],
        "credentials": "none",
        "paid": False,
        "supports": ["catalog", "history", "live", "configure"],
        "localGateway": True,
        "settings": [
            {"name": "terminalPath", "label": mark("Terminal"), "type": "string", "secret": False, "required": False},
            {"name": "timezoneRule", "label": mark("Server timezone rule"), "type": "choice",
             "choices": list(TZ_CHOICES), "secret": False, "required": False},
        ],
    }

    poll_seconds = 0.1  # 100ms live tick polling -> tick-to-screen p95 well under 0.5s

    def __init__(self, market, *, worker: _WorkerClient | None = None):
        super().__init__(market)
        self.cache = DocumentStore(market.root, "mt5-cache")
        self.worker = worker or _WorkerClient()
        self._state: dict[str, Any] = self.cache.read("state") or {}
        self._state.setdefault("inferredByServer", {})
        self._specs: dict[str, dict[str, Any]] = {}
        self._connected_path: str | None = None
        self._connect_lock = asyncio.Lock()
        self._tz_failed_servers: set[str] = set()
        self._quote_poller = _Mt5QuotePoller(self)
        self._restore_cached_calendar()

    def _restore_cached_calendar(self) -> None:
        inferred_map: dict[str, str] = dict(self._state.get("inferredByServer") or {})
        legacy_server = self._state.get("server")
        legacy_rule = self._state.get("inferredTimezoneRule")
        if legacy_server and legacy_rule and legacy_server not in inferred_map:
            inferred_map[legacy_server] = legacy_rule
            self._state["inferredByServer"] = inferred_map
        for srv, srv_rule in inferred_map.items():
            if not srv:
                continue
            eff = self._effective_rule(srv)
            tz, cutoff = calendar_spec_for_rule(eff or srv_rule or "ny17")
            calendars.register_calendar(
                f"mt5:{srv}",
                timezone=tz,
                day_start=cutoff,
                verified=bool(eff or srv_rule),
            )
        server = self._state.get("server")
        if server:
            rule = self._effective_rule(server)
            tz, cutoff = calendar_spec_for_rule(rule or "ny17")
            calendars.register_calendar(
                f"mt5:{server}",
                timezone=tz,
                day_start=cutoff,
                verified=bool(rule),
            )

    def _save_state(self) -> None:
        self.cache.write("state", self._state)

    def _inferred_rule(self, server: str | None = None) -> str | None:
        srv = server or self._state.get("server")
        inferred_map = self._state.get("inferredByServer") or {}
        if srv and srv in inferred_map and inferred_map[srv]:
            return str(inferred_map[srv])
        if srv is None or srv == self._state.get("server"):
            return self._state.get("inferredTimezoneRule")
        return None

    def _effective_rule(self, server: str | None = None) -> str | None:
        chosen = self.settings.get("timezoneRule")
        if chosen and chosen != "auto":
            return str(chosen)
        return self._inferred_rule(server)

    def _resolved_terminal_path(self) -> str | None:
        configured = self.settings.get("terminalPath")
        if configured and Path(configured).is_file():
            return str(configured)
        cached = self._state.get("terminalPath")
        if cached and Path(cached).is_file():
            return str(cached)
        terminals = discover_terminals()
        if terminals:
            return terminals[0]["path"]
        return None

    def cached_status(self) -> dict[str, Any]:
        """Offline-friendly metadata for UI (discovered terminals, account, maxbars, timezone state)."""
        terminals = list(discover_terminals())
        path = self._resolved_terminal_path()
        running = bool(path and find_running_terminal_pid(path) is not None)
        if path:
            path_norm = os.path.normcase(os.path.abspath(path))
            known_norms = {os.path.normcase(os.path.abspath(item["path"])) for item in terminals}
            if path_norm not in known_norms:
                terminals.insert(0, {
                    "label": Path(path).parent.name or "MetaTrader 5",
                    "path": path,
                    "running": running,
                })
        maxbars = int(self._state.get("maxbars") or 100000)
        acct_info = self._state.get("account")
        acct_label = (
            str(acct_info.get("login"))
            if isinstance(acct_info, dict) and acct_info.get("login")
            else (str(acct_info) if acct_info else None)
        )
        cached_path = self._state.get("terminalPath")
        cached_norm = os.path.normcase(os.path.abspath(cached_path)) if cached_path else None
        server = self._state.get("server")
        chosen = self.settings.get("timezoneRule")
        inferred_rule = self._inferred_rule(server)
        effective = self._effective_rule(server)
        earliest_1m_ns = _maxbars_horizon_ns(now_ns(), maxbars, 60 * NS, effective or "ny17", skip_weekends=True)
        earliest_1m_month = datetime.fromtimestamp(earliest_1m_ns // NS, UTC).strftime("%Y-%m")
        timezone_inferred = bool(inferred_rule and (not chosen or chosen == "auto"))
        return {
            "terminals": [
                {
                    "label": item["label"],
                    "folder": item["label"],
                    "path": item["path"],
                    "running": item["running"],
                    "server": (
                        server
                        if cached_norm and os.path.normcase(os.path.abspath(item["path"])) == cached_norm
                        else None
                    ),
                    "account": (
                        acct_label
                        if cached_norm and os.path.normcase(os.path.abspath(item["path"])) == cached_norm
                        else None
                    ),
                }
                for item in terminals
            ],
            "path": path,
            "selectedPath": path,
            "running": running,
            "server": server,
            "account": acct_label,
            "maxbars": maxbars,
            "earliest1mMonth": earliest_1m_month,
            "timezoneRule": chosen or "auto",
            "inferredTimezoneRule": inferred_rule,
            "effectiveTimezoneRule": effective,
            "timezoneInferred": timezone_inferred,
            "timezoneLabel": _rule_label(effective),
            "needsTimezoneSelection": bool(server) and effective is None,
            "observedAt": self._state.get("observedAt"),
        }

    def cached_specs(self, server: str) -> dict[str, Any]:
        if server not in self._specs:
            doc = self.cache.read(f"specs-{server}")
            self._specs[server] = doc or {"server": server, "observedAt": None, "symbols": {}}
        return self._specs[server]

    def cfd_terms(self, record: dict) -> dict[str, Any] | None:
        """Return offline-cached ``CfdExecutionMaterial`` for an ``mt5:<server>:<symbol>`` record."""
        venue = record.get("venueId") or ""
        if not venue.lower().startswith("mt5:"):
            return None
        server = venue[4:]
        doc = self.cached_specs(server)
        symbols = doc.get("symbols") or {}
        key = record.get("nativeId") or record.get("displaySymbol") or record["symbol"]
        raw = symbols.get(key)
        if raw is None:
            upper = key.upper()
            raw = next((v for k, v in symbols.items() if k.upper() == upper), None)
        if raw is None:
            return None
        rule = self._effective_rule(server)
        if rule:
            tz, cutoff = calendar_spec_for_rule(rule)
        else:
            cal_id = f"mt5:{server}"
            tz = calendars.timezone(cal_id)
            cutoff = calendars.day_start(cal_id)
        account_currency = doc.get("accountCurrency")
        if not account_currency and self._state.get("server") == server:
            acct = self._state.get("account")
            if isinstance(acct, dict):
                account_currency = acct.get("currency")
        return symbol_to_cfd_material(
            raw,
            doc.get("observedAt") or iso_of_ns(now_ns()),
            timezone=tz,
            day_start=cutoff,
            account_currency=str(account_currency) if account_currency else None,
        )

    async def launch_plan(self, source_id: str, *, terminal_path: str | None = None) -> dict[str, Any]:
        path = terminal_path or self._resolved_terminal_path()
        if not path or not Path(path).is_file():
            return {"alreadyRunning": False, "argv": None,
                    "message": t("No installed MetaTrader 5 terminal was found on this computer")}
        pid = await in_worker(find_running_terminal_pid, path)
        if pid is not None:
            return {"alreadyRunning": True, "pid": pid, "message": t("MetaTrader 5 is already running")}
        exe = Path(path)
        argv = [str(exe)]
        if is_portable_terminal(exe):
            argv.append("/portable")
        return {"alreadyRunning": False, "argv": argv, "cwd": str(exe.parent),
                "message": t("Started MetaTrader 5")}

    def supports_real_trades(self, server: str | None, symbol: str) -> bool:
        """True when cached MT5 symbol spec indicates exchange/last-price real trade ticks (chartMode == 1)."""
        srv = server or self._state.get("server")
        if not srv:
            return False
        doc = self._specs.get(srv) or self.cache.read(f"specs-{srv}")
        if not doc:
            return False
        symbols = doc.get("symbols") or {}
        raw = symbols.get(symbol)
        if raw is None:
            upper = symbol.upper()
            raw = next((v for k, v in symbols.items() if k.upper() == upper), None)
        if not raw:
            return False
        # SYMBOL_CHART_MODE_LAST == 1 (exchange instruments with real last trade price & volume)
        return int(raw.get("chartMode") or 0) == 1

    async def describe(self, source_id: str) -> dict:
        server = self._state.get("server")
        markets = [f"mt5:{server}"] if server else ["mt5:*"]
        scope = {"markets": markets}
        maxbars = int(self._state.get("maxbars") or 100000)
        bar_rows = max(500, min(MT5_HISTORY_PAGE_BARS, maxbars - 100))
        periods = [(tf, "2010-01-01", bar_rows) for tf in _TIMEFRAMES]
        return coverage([
            row(scope, "listings"),
            row(scope, "bars", periods, live="realtime", live_periods=list(_TIMEFRAMES), price_bases=["last"]),
            row(scope, "quotes", live="realtime"),
            row(scope, "trades", [("1m", "2020-01-01", 100000)], live="realtime"),
        ], concurrency=1, rpm=None)

    async def _on_connected(self, server: str, *, wait_catalog: bool = False) -> None:
        """Refresh coverage, clear stale ``mt5:*`` catalog failure, and load broker listings."""
        if not server:
            return
        entry = self.market.registry.entry("mt5") if hasattr(self.market, "registry") else None
        if entry is not None:
            entry.coverage = await self.describe("mt5")
            if entry.problem and entry.problem.get("code") == "local_program_off":
                entry.problem = None
            if entry.failed and entry.failed.get("code") == "local_program_off":
                entry.failed = None
        if not hasattr(self.market, "identity") or not hasattr(self.market, "instruments"):
            return
        await in_worker(self.market.identity.clear_catalog_state, "mt5:*", "listings")
        market_key = f"mt5:{server}"
        cats = await in_worker(self.market.identity.catalogs)
        already_ready = any(
            c["venue"] == market_key and c["family"] == "listings" and c["state"] == "ready"
            for c in cats
        )
        if not already_ready:
            task = self.market.instruments.load("mt5", market_key, "listings")
            if wait_catalog:
                await task

    async def probe(self, source_id: str) -> dict[str, Any]:
        """Connectivity check used by write_source(test / test_all) without launching MT5."""
        self._tz_failed_servers.clear()
        self._connected_path = None
        info = await self._connect(auto_catalog=False)
        server = info["account"]["server"] or self._state.get("server") or "MetaTrader5"
        await self._on_connected(server, wait_catalog=True)
        return info

    async def _ensure_session(self, path: str) -> str:
        """Reuse the active MT5 connection metadata instead of firing a connect RPC before every history page."""
        server = self._state.get("server")
        if self._connected_path == path and server:
            return server
        async with self._connect_lock:
            server = self._state.get("server")
            if self._connected_path == path and server:
                return server
            info = await self._connect()
            return info["account"]["server"] or self._state.get("server") or "MetaTrader5"

    async def _connect(self, *, auto_catalog: bool = True) -> dict[str, Any]:
        path = self._resolved_terminal_path()
        if not path:
            raise _off_error("mt5_not_found")
        prev_server = self._state.get("server")
        prev_path = self._connected_path
        info = await self.worker.call("connect", path=path)
        acct = info["account"]
        term = info["terminal"]
        server = acct["server"] or "MetaTrader5"
        if prev_server != server or prev_path != path:
            self._tz_failed_servers.clear()
        self._connected_path = path
        self._state.update({
            "terminalPath": path,
            "server": server,
            "account": acct,
            "maxbars": int(term.get("maxbars") or 100000),
            "observedAt": iso_of_ns(now_ns()),
        })
        await in_worker(self._save_state)
        self._restore_cached_calendar()
        if auto_catalog and prev_server != server:
            await self._on_connected(server, wait_catalog=False)
        return info

    async def _ensure_timezone(self, path: str, server: str, symbols: list[dict[str, Any]] | None = None) -> str:
        rule = self._effective_rule(server)
        if rule:
            self._tz_failed_servers.discard(server)
            return rule
        if server in self._tz_failed_servers:
            return "ny17"
        # Pick benchmark FX symbol for H1 timezone inference.
        if symbols is None:
            cached = self.cached_specs(server).get("symbols") or {}
            if cached:
                symbols = [{"name": k, **v} for k, v in cached.items()]
        bench_candidates: list[str] = []
        if symbols:
            names = {s["name"].upper(): s["name"] for s in symbols}
            for pref in ("EURUSD", "GBPUSD", "USDJPY", "XAUUSD"):
                if pref in names:
                    bench_candidates.append(names[pref])
            if not bench_candidates:
                for pref in ("EURUSD", "GBPUSD", "USDJPY", "XAUUSD"):
                    for up, orig in names.items():
                        if up.startswith(pref):
                            bench_candidates.append(orig)
                            break
            if not bench_candidates:
                for s in symbols:
                    if infer_asset_class(s["name"], s.get("path", "")) in ("fx", "precious_metal"):
                        bench_candidates.append(s["name"])
                        break
        else:
            bench_candidates = ["EURUSD", "GBPUSD", "USDJPY", "XAUUSD"]
        now_s = now_ns() // NS
        start_s = now_s - 365 * 86400
        # Add +14h to end_s so UTC+2..+14 broker server times aren't truncated on the current day.
        end_s = now_s + 14 * 3600
        for bench in bench_candidates[:2]:
            try:
                res = await self.worker.call("rates_range", path=path, symbol=bench, timeframe="1h",
                                             start=start_s, end=end_s)
                rows = res.get("rows") or []
                if not rows:
                    continue
                inferred = infer_server_timezone(rows, now_utc_sec=now_s)
                self._state["inferredTimezoneRule"] = inferred["rule"]
                self._state["timezoneCandidates"] = inferred["candidates"]
                if inferred["rule"]:
                    self._state.setdefault("inferredByServer", {})[server] = inferred["rule"]
                await in_worker(self._save_state)
                if inferred["rule"]:
                    self._restore_cached_calendar()
                    return inferred["rule"]
                break
            except MarketError:
                continue
        # Default fallback until user picks in preset selector; cache negative result for this session.
        self._tz_failed_servers.add(server)
        self._restore_cached_calendar()
        return "ny17"

    async def catalog(self, source_id: str, scope: dict, environment: str, cursor: str | None
                      ) -> tuple[list[dict], str | None]:
        path = self._resolved_terminal_path()
        if not path:
            raise _off_error()
        res = await self.worker.call("symbols", path=path)
        acct = res["account"]
        term = res["terminal"]
        server = acct["server"] or "MetaTrader5"
        observed = iso_of_ns(now_ns())
        self._connected_path = path
        self._state.update({
            "terminalPath": path,
            "server": server,
            "account": acct,
            "maxbars": int(term.get("maxbars") or 100000),
            "observedAt": observed,
        })
        await in_worker(self._save_state)
        raw_symbols = res.get("symbols") or []
        self._tz_failed_servers.discard(server)
        await self._ensure_timezone(path, server, raw_symbols)

        spec_map = {item["name"]: item for item in raw_symbols}
        doc = {
            "server": server,
            "accountCurrency": acct.get("currency") or None,
            "observedAt": observed,
            "symbols": spec_map,
        }
        self._specs[server] = doc
        await in_worker(self.cache.write, f"specs-{server}", doc)

        market_key = f"mt5:{server}"
        calendar_id = market_key
        candidates = []
        for item in raw_symbols:
            sym = item["name"]
            asset_class = infer_asset_class(sym, item.get("path", ""))
            candidates.append({
                "type": "listing",
                "market": market_key,
                "code": sym,
                "displaySymbol": sym,
                "nativeId": sym,
                "name": item.get("description") or sym,
                "marketType": "cfd",
                "assetClass": asset_class,
                "currency": item.get("currencyProfit") or acct.get("currency") or "USD",
                "base": item.get("currencyBase") or None,
                "quote": item.get("currencyProfit") or None,
                "contractSize": np.format_float_positional(float(item.get("contractSize") or 1.0), trim="-"),
                "calendarId": "24_7" if asset_class == "crypto" else calendar_id,
            })
        return candidates, None

    async def history(self, source_id: str, target: Target, kind: str, timeframe: str | None, price_basis: str,
                      start: int, end: int, archive: tuple[str, int] | None = None) -> History:
        path = self._resolved_terminal_path()
        if not path:
            raise _off_error()
        server = await self._ensure_session(path)
        rule = await self._ensure_timezone(path, server)
        native = target.instrument.get("nativeId") or target.instrument.get("displaySymbol") or target.instrument["symbol"]

        if kind == "quotes":
            return await self._ticks_history(path, native, rule, start, end)
        if kind == "trades":
            return await self._trades_history(path, native, rule, start, end)
        if kind != "bars":
            raise MarketError("unsupported", t("MetaTrader 5 does not provide {kind}", kind=kind), source_id=self.id)

        tf = timeframe or "1m"
        step = timeframe_nanoseconds(tf)
        maxbars = int(self._state.get("maxbars") or 100000)
        page_bars = max(500, min(MT5_HISTORY_PAGE_BARS, maxbars - 100))
        page_span = page_bars * step
        stop = min(end, start + page_span)
        nxt = stop if stop < end else None

        # Chunk large ranges so live 100ms polls can preempt between IPC chunks via _PriorityGate.
        chunk_span = min(page_bars, MT5_CHUNK_BARS) * step
        raw_rows: list[list[float]] = []
        chunk_start = start
        try:
            while chunk_start < stop:
                chunk_stop = min(stop, chunk_start + chunk_span)
                req_start_s = utc_to_server_sec(max(chunk_start, 0) // NS, rule)
                req_end_s = utc_to_server_sec(max(chunk_stop, 0) // NS, rule)
                res = await self.worker.call("rates_range", path=path, symbol=native, timeframe=tf,
                                             start=req_start_s, end=req_end_s)
                raw_rows.extend(res.get("rows") or [])
                chunk_start = chunk_stop
        except MarketError:
            self._connected_path = None
            raise

        # Detect MT5's maxbars silent out-of-range behavior (empty or 1 boundary bar outside requested span).
        cal_id = target.instrument.get("calendarId") or f"mt5:{server}"
        skip_weekends = (target.instrument.get("assetClass") or "") != "crypto"
        maxbars_horizon = _maxbars_horizon_ns(now_ns(), maxbars, step, rule, skip_weekends=skip_weekends)
        is_weekend = skip_weekends and _is_weekend_window(start, stop, rule)
        if not raw_rows or (len(raw_rows) == 1 and server_to_utc_sec(int(raw_rows[0][0]), rule) * NS >= stop):
            if start < maxbars_horizon and not is_weekend:
                prob = MarketError(
                    "no_data",
                    t("Beyond MetaTrader 5 Max bars in chart limit ({maxbars} bars)", maxbars=maxbars),
                    source_id=self.id,
                ).problem()
                return History(bars.empty(), next=nxt, unavailable=[(start, stop, now_ns() + DAY_NS, prob)])
            holes = [] if is_weekend else await in_worker(
                bar_gaps.find_missing_bar_spans,
                cal_id, tf, "regular", start, stop, np.empty(0, dtype=np.int64),
            )
            if holes:
                return History(bars.empty(), next=nxt, partial_holes=holes)
            return History(bars.empty(), next=nxt, empty_reason="source_has_none")

        arr = np.asarray(raw_rows, dtype=np.float64)
        server_ms = arr[:, 0].astype(np.int64) * 1000
        times = server_to_utc_ns_array(server_ms, rule)
        # Prefer real_volume when available (> 0), else tick_volume.
        real_vol = arr[:, 6]
        tick_vol = arr[:, 5]
        vol = np.where(real_vol > 0, real_vol, tick_vol)
        if tf == "1d" and calendars.canonical(cal_id) != calendars.CONTINUOUS:
            _, close_times = calendars.daily_times(cal_id, calendars.trading_day(cal_id, times + 12 * 3600 * NS))
        else:
            close_times = times + step
        cols_dict = {
            "time": times,
            "close_time": close_times,
            "open": arr[:, 1],
            "high": arr[:, 2],
            "low": arr[:, 3],
            "close": arr[:, 4],
            "volume": vol,
        }
        if arr.shape[1] > 7:
            cols_dict["spread"] = arr[:, 7]
        cols = bars.sort_unique(cols_dict)
        cols = bars.window(cols, start, stop)
        if not bars.length(cols) and start < maxbars_horizon and not is_weekend:
            prob = MarketError(
                "no_data",
                t("Beyond MetaTrader 5 Max bars in chart limit ({maxbars} bars)", maxbars=maxbars),
                source_id=self.id,
            ).problem()
            return History(bars.empty(), next=nxt, unavailable=[(start, stop, now_ns() + DAY_NS, prob)])
        holes = [] if is_weekend else await in_worker(
            bar_gaps.find_missing_bar_spans,
            cal_id, tf, "regular", start, stop, cols["time"] if bars.length(cols) else np.empty(0, dtype=np.int64),
        )
        if not bars.length(cols) and not holes:
            return History(bars.empty(), next=nxt, empty_reason="source_has_none")
        return History(cols, next=nxt, partial_holes=holes)

    async def _ticks_history(self, path: str, native: str, rule: str, start: int, end: int) -> History:
        # Page ticks one day at a time to keep IPC frames bounded.
        stop = min(end, start + DAY_NS)
        nxt = stop if stop < end else None
        req_start_s = utc_to_server_sec(max(start, 0) // NS, rule)
        req_end_s = utc_to_server_sec(max(stop, 0) // NS, rule)
        try:
            res = await self.worker.call("ticks_range", path=path, symbol=native, start=req_start_s, end=req_end_s)
        except MarketError:
            self._connected_path = None
            raise
        t_msc = res.get("time_msc") or []
        if not t_msc:
            return History({}, next=nxt, empty_reason=None if nxt else "source_has_none")
        server_ms = np.asarray(t_msc, dtype=np.int64)
        times = server_to_utc_ns_array(server_ms, rule)
        cols = {
            "time": times,
            "bid": np.asarray(res["bid"], dtype=np.float64),
            "ask": np.asarray(res["ask"], dtype=np.float64),
            "flags": np.asarray(res["flags"], dtype=np.int32),
        }
        # Keep rows strictly inside [start, stop) sorted by time (preserving duplicate-ms tick order!).
        mask = (times >= start) & (times < stop)
        if not mask.any():
            return History({}, next=nxt, empty_reason=None if nxt else "source_has_none")
        cols = {k: v[mask] for k, v in cols.items()}
        order = np.argsort(cols["time"], kind="mergesort")
        cols = {k: v[order] for k, v in cols.items()}
        return History(cols, next=nxt)

    async def _trades_history(self, path: str, native: str, rule: str, start: int, end: int) -> History:
        """Page exchange trade ticks (``COPY_TICKS_TRADE``) one day at a time."""
        stop = min(end, start + DAY_NS)
        nxt = stop if stop < end else None
        req_start_s = utc_to_server_sec(max(start, 0) // NS, rule)
        req_end_s = utc_to_server_sec(max(stop, 0) // NS, rule)
        try:
            res = await self.worker.call("trades_range", path=path, symbol=native, start=req_start_s, end=req_end_s)
        except MarketError:
            self._connected_path = None
            raise
        cols = parse_mt5_trade_ticks(res, rule, start, stop)
        if not cols:
            return History({}, next=nxt, empty_reason=None if nxt else "source_has_none")
        return History(cols, next=nxt)

    async def quotes(self, source_id: str, targets: list[Target], basis: str) -> dict[str, dict]:
        path = self._resolved_terminal_path()
        if not path:
            raise _off_error()
        server = await self._ensure_session(path)
        rule = await self._ensure_timezone(path, server)
        names = [t_.instrument.get("nativeId") or t_.instrument.get("displaySymbol") or t_.instrument["symbol"]
                 for t_ in targets]
        try:
            res = await self.worker.call("ticks_last", path=path, symbols=names)
        except MarketError:
            self._connected_path = None
            raise
        ticks = res.get("ticks") or {}
        out: dict[str, dict] = {}
        for target, name in zip(targets, names, strict=True):
            inst_id = target.instrument["instrumentId"]
            tick = ticks.get(name)
            if not tick:
                out[inst_id] = {"problem": MarketError("no_data", t("No tick for {name}", name=name),
                                                       source_id=self.id).problem()}
                continue
            ts_ns = int(server_to_utc_ns_array(np.asarray([int(tick["time_msc"])], dtype=np.int64), rule)[0])
            ts = str(ts_ns)
            bid, ask = float(tick["bid"]), float(tick["ask"])
            last = float(tick["last"]) if tick.get("last") else bid
            price = last if last > 0 else bid if bid > 0 else ask
            out[inst_id] = {
                "quote": {
                    "price": np.format_float_positional(price, trim="-"),
                    "last": np.format_float_positional(last, trim="-") if last > 0 else None,
                    "bid": np.format_float_positional(bid, trim="-") if bid > 0 else None,
                    "ask": np.format_float_positional(ask, trim="-") if ask > 0 else None,
                    "mark": None,
                    "index": None,
                    "change": None,
                    "changePercent": None,
                    "changeBasis": None,
                    "asOf": ts,
                    "fieldAsOf": {"price": ts, "bid": ts, "ask": ts},
                    "delayed": False,
                }
            }
        return out

    async def _live_quotes(self, native: str, rule: str):
        queue = self._quote_poller.subscribe(native, rule)
        try:
            while True:
                event = await queue.get()
                if event is _CLOSED:
                    return
                yield event
        finally:
            self._quote_poller.unsubscribe(native, queue)

    async def live(self, source_id: str, target: Target, kind: str, timeframe: str | None,
                   price_basis: str = "last", depth: int | None = None):
        path = self._resolved_terminal_path()
        if not path:
            raise _off_error()
        native = target.instrument.get("nativeId") or target.instrument.get("displaySymbol") or target.instrument["symbol"]
        if kind == "quotes":
            server = await self._ensure_session(path)
            rule = await self._ensure_timezone(path, server)
            async for event in self._live_quotes(native, rule):
                yield event
            return
        info = await self._connect()
        server = info["account"]["server"] or self._state.get("server") or "MetaTrader5"
        rule = await self._ensure_timezone(path, server)
        tf = timeframe or "1m"
        step = timeframe_nanoseconds(tf) if kind == "bars" else 60 * NS
        cal_id = target.instrument.get("calendarId") or f"mt5:{server}"
        term_info = info.get("terminal") or {}
        if term_info.get("connected") is False:
            degraded = True
            yield {"type": "gap", "problem": _disconnected_error().problem()}
        else:
            degraded = False
            yield {"type": "subscribed", "mode": "live"}

        last_trade_msc = utc_to_server_sec(now_ns() // NS, rule) * 1000
        last_msc_counts: Counter[tuple[float, float, int]] = Counter()
        last_msc_emitted = 0
        current_open: int | None = None
        last_bar_sig: tuple[int, float, float, float, float, float] | None = None
        while True:
            try:
                if kind == "trades":
                    res = await self.worker.call("ticks_from", path=path, symbol=native, from_msc=last_trade_msc)
                else:
                    res = await self.worker.call("rates_last", path=path, symbol=native, timeframe=tf, count=2)
            except MarketError as exc:
                self._connected_path = None
                degraded = True
                yield {"type": "gap", "problem": exc.problem()}
                await asyncio.sleep(min(2.0, max(self.poll_seconds * 20, 0.02)))
                continue
            if res.get("connected") is False:
                if not degraded:
                    degraded = True
                    yield {"type": "gap", "problem": _disconnected_error().problem()}
                await asyncio.sleep(min(2.0, max(self.poll_seconds * 10, 0.02)))
                continue
            if degraded:
                degraded = False
                yield {"type": "subscribed", "mode": "live"}

            if kind == "trades":
                t_mscs = res.get("time_msc") or []
                lasts = res.get("last") or []
                vols = res.get("volume") or []
                flags_list = res.get("flags") or []
                if t_mscs:
                    server_ms = np.asarray(t_mscs, dtype=np.int64)
                    ts_arr = server_to_utc_ns_array(server_ms, rule)
                    out_rows: list[dict[str, Any]] = []
                    batch_counts_at_last: Counter[tuple[float, float, int]] = Counter()
                    for i, raw_msc in enumerate(t_mscs):
                        msc = int(raw_msc)
                        if msc < last_trade_msc:
                            continue
                        px = float(lasts[i]) if i < len(lasts) else 0.0
                        vol = float(vols[i]) if i < len(vols) else 0.0
                        fl = int(flags_list[i]) if i < len(flags_list) else 0
                        if px <= 0 or vol <= 0:
                            continue
                        sig = (px, vol, fl)
                        if msc == last_trade_msc:
                            batch_counts_at_last[sig] += 1
                            if batch_counts_at_last[sig] <= last_msc_counts[sig]:
                                continue
                            last_msc_counts[sig] = batch_counts_at_last[sig]
                            seq = last_msc_emitted
                            last_msc_emitted += 1
                        else:
                            last_trade_msc = msc
                            last_msc_counts = Counter({sig: 1})
                            batch_counts_at_last = Counter({sig: 1})
                            seq = 0
                            last_msc_emitted = 1
                        is_buy = bool(fl & TICK_FLAG_BUY)
                        is_sell = bool(fl & TICK_FLAG_SELL)
                        side = "buy" if (is_buy and not is_sell) else "sell" if (is_sell and not is_buy) else None
                        out_rows.append({
                            "id": f"{msc}:{seq}",
                            "time": str(int(ts_arr[i])),
                            "price": np.format_float_positional(px, trim="-"),
                            "amount": np.format_float_positional(vol, trim="-"),
                            "side": side,
                        })
                    if out_rows:
                        yield {"type": "trades", "rows": out_rows}
            elif kind == "bars":
                raw_rows = res.get("rows") or []
                if raw_rows:
                    arr = np.asarray(raw_rows, dtype=np.float64)
                    server_ms = arr[:, 0].astype(np.int64) * 1000
                    times = server_to_utc_ns_array(server_ms, rule)
                    if tf == "1d" and calendars.canonical(cal_id) != calendars.CONTINUOUS:
                        _, closes = calendars.daily_times(cal_id, calendars.trading_day(cal_id, times + 12 * 3600 * NS))
                    else:
                        closes = times + step
                    real_vol = arr[:, 6]
                    tick_vol = arr[:, 5]
                    vols = np.where(real_vol > 0, real_vol, tick_vol)

                    def _bar_dict(idx: int) -> dict[str, Any]:
                        return {
                            "time": int(times[idx]),
                            "close_time": int(closes[idx]),
                            "open": float(arr[idx, 1]),
                            "high": float(arr[idx, 2]),
                            "low": float(arr[idx, 3]),
                            "close": float(arr[idx, 4]),
                            "volume": float(vols[idx]),
                        }

                    latest_open = int(times[-1])
                    poll_kind, closed_idx = bar_gaps.classify_mt5_poll(current_open, times)
                    if poll_kind == "closed" and closed_idx is not None:
                        # Emit finalized previous bar with authoritative MT5 tick/real volume.
                        yield {"type": "bar", "row": _bar_dict(closed_idx), "closed": True}
                    elif poll_kind == "gap":
                        # Sleep/stall/sync lag skipped past current_open: let Upstream.catch_up backfill
                        # the skipped closed bars before advancing current_open.
                        yield {"type": "gap", "problem": None}
                        yield {"type": "subscribed", "mode": "live"}
                        if closed_idx is not None:
                            yield {"type": "bar", "row": _bar_dict(closed_idx), "closed": True}
                    current_open = latest_open
                    latest = _bar_dict(-1)
                    sig = (latest["time"], latest["open"], latest["high"], latest["low"], latest["close"], latest["volume"])
                    if sig != last_bar_sig:
                        last_bar_sig = sig
                        yield {"type": "bar", "row": latest, "closed": False}
            await asyncio.sleep(self.poll_seconds)

    async def configure(self, source_id: str, values: dict[str, Any]) -> bool:
        await super().configure(source_id, values)
        if "timezoneRule" in values:
            self._tz_failed_servers.clear()
            self._restore_cached_calendar()
        if "terminalPath" in values and values["terminalPath"]:
            self._tz_failed_servers.clear()
            self._connected_path = None
            self._state["terminalPath"] = str(values["terminalPath"])
            await in_worker(self._save_state)
        return self.key_configured

    async def close(self) -> None:
        self._connected_path = None
        await self._quote_poller.close()
        await self.worker.close()
