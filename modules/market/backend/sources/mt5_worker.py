"""Isolated child-process worker for MetaTrader 5 (``MetaTrader5`` C extension).

Runs over newline-delimited JSON on stdin/stdout so blocking MT5 IPC calls never touch
Market's asyncio event loop. Before calling ``mt5.initialize(path=...)``, this worker
strictly verifies that ``terminal64.exe`` at that exact normalized path is already running
so it NEVER silently spawns a terminal or hangs for 60s with IPC timeout ``-10005``.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import json
import os
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# Windows process inspection via Toolhelp32 + QueryFullProcessImageNameW (zero subprocess overhead).
_TH32CS_SNAPPROCESS = 0x00000002
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_PID_CHECK_TTL = 2.0


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", ctypes.wintypes.DWORD),
        ("cntUsage", ctypes.wintypes.DWORD),
        ("th32ProcessID", ctypes.wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
        ("th32ModuleID", ctypes.wintypes.DWORD),
        ("cntThreads", ctypes.wintypes.DWORD),
        ("th32ParentProcessID", ctypes.wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", ctypes.wintypes.DWORD),
        ("szExeFile", ctypes.c_wchar * 260),
    ]


def find_running_terminal_pid(terminal_path: str) -> int | None:
    """Return PID if ``terminal64.exe`` at ``terminal_path`` is currently running, else None."""
    if sys.platform != "win32":
        return None
    try:
        want = os.path.normcase(os.path.realpath(terminal_path))
    except OSError:
        want = os.path.normcase(os.path.abspath(terminal_path))
    want_name = os.path.basename(want)

    kernel32 = ctypes.windll.kernel32
    snapshot = kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if snapshot == ctypes.wintypes.HANDLE(-1).value:
        return None
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        if not kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            return None
        buf = ctypes.create_unicode_buffer(1024)
        while True:
            exe_name = os.path.normcase(entry.szExeFile)
            if exe_name == want_name:
                pid = int(entry.th32ProcessID)
                handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
                if handle:
                    try:
                        size = ctypes.wintypes.DWORD(len(buf))
                        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                            try:
                                proc_path = os.path.normcase(os.path.realpath(buf.value))
                            except OSError:
                                proc_path = os.path.normcase(os.path.abspath(buf.value))
                            if proc_path == want:
                                return pid
                    finally:
                        kernel32.CloseHandle(handle)
            if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                break
    finally:
        kernel32.CloseHandle(snapshot)
    return None


def is_portable_terminal(terminal_path: str | Path) -> bool:
    """Return True only when an MT5 directory is explicitly portable.

    Standard MT5 installs (including on non-C drives) ship a ``Config/`` folder beside
    ``terminal64.exe`` while keeping user accounts under ``%APPDATA%``. Only treat a folder
    as portable when ``config/accounts.dat`` or an explicit portable marker sits beside it.
    """
    root = Path(terminal_path).parent
    return (
        (root / "config" / "accounts.dat").is_file()
        or (root / "Config" / "accounts.dat").is_file()
        or (root / ".portable").is_file()
        or (root / "portable.ini").is_file()
    )


def discover_terminals() -> list[dict[str, Any]]:
    """Discover installed MetaTrader 5 terminals via ``%APPDATA%\\MetaQuotes\\Terminal\\*\\origin.txt``."""
    found: dict[str, dict[str, Any]] = {}
    appdata = os.environ.get("APPDATA")
    if appdata:
        root = Path(appdata) / "MetaQuotes" / "Terminal"
        if root.is_dir():
            for child in root.iterdir():
                origin = child / "origin.txt"
                if not origin.is_file():
                    continue
                try:
                    raw = origin.read_bytes()
                    text = raw.decode("utf-16") if raw.startswith((b"\xff\xfe", b"\xfe\xff")) or b"\x00" in raw[:4] \
                        else raw.decode("utf-8", errors="replace")
                    install_dir = Path(text.strip().lstrip("\ufeff"))
                except OSError:
                    continue
                exe = install_dir / "terminal64.exe"
                if exe.is_file():
                    key = os.path.normcase(str(exe))
                    found[key] = {
                        "path": str(exe),
                        "label": install_dir.name or "MetaTrader 5",
                        "dataHash": child.name,
                        "running": find_running_terminal_pid(str(exe)) is not None,
                    }
    default_exe = Path(r"C:\Program Files\MetaTrader 5\terminal64.exe")
    if default_exe.is_file():
        key = os.path.normcase(str(default_exe))
        if key not in found:
            found[key] = {
                "path": str(default_exe),
                "label": default_exe.parent.name,
                "dataHash": None,
                "running": find_running_terminal_pid(str(default_exe)) is not None,
            }
    return sorted(found.values(), key=lambda item: (not item["running"], item["label"].lower()))


class _WorkerState:
    def __init__(self):
        self.mt5 = None
        self.connected_path: str | None = None
        self._cached_pid: int | None = None
        self._pid_checked_at: float = 0.0
        self._selected_symbols: set[str] = set()
        self._symbol_points: dict[str, float] = {}

    def _import_mt5(self):
        if self.mt5 is None:
            import MetaTrader5 as mt5
            self.mt5 = mt5
        return self.mt5

    def _disconnect_local(self) -> None:
        if self.connected_path is not None and self.mt5 is not None:
            try:
                self.mt5.shutdown()
            except (RuntimeError, OSError) as exc:
                sys.stderr.write(f"mt5.shutdown warning: {exc}\n")
        self.connected_path = None
        self._cached_pid = None
        self._pid_checked_at = 0.0
        self._selected_symbols.clear()
        self._symbol_points.clear()

    def _select_symbol(self, mt5, symbol: str) -> None:
        if symbol not in self._selected_symbols:
            mt5.symbol_select(symbol, True)  # add-only, never remove from Market Watch
            self._selected_symbols.add(symbol)

    def _symbol_point(self, mt5, symbol: str) -> float:
        cached = self._symbol_points.get(symbol)
        if cached is not None:
            return cached
        info = mt5.symbol_info(symbol) if hasattr(mt5, "symbol_info") else None
        point = float(getattr(info, "point", 0.0) or 0.0) if info is not None else 0.0
        if point <= 0.0 and info is not None:
            digits = int(getattr(info, "digits", 0) or 0)
            if digits > 0:
                point = 10.0 ** -digits
        if point > 0.0:
            self._symbol_points[symbol] = point
        return point

    def ensure_connected(self, path: str) -> dict[str, Any]:
        if not path or not Path(path).is_file():
            raise _WorkerFault("local_program_off", "mt5_not_found")
        norm = os.path.normcase(os.path.abspath(path))
        now = time.monotonic()
        if (
            self.connected_path == norm
            and self._cached_pid is not None
            and (now - self._pid_checked_at) < _PID_CHECK_TTL
        ):
            pid = self._cached_pid
        else:
            pid = find_running_terminal_pid(path)
            if pid is None:
                self._disconnect_local()
                raise _WorkerFault("local_program_off", "mt5_not_running")
            self._cached_pid = pid
            self._pid_checked_at = now
        mt5 = self._import_mt5()
        if self.connected_path != norm:
            if self.connected_path is not None:
                try:
                    mt5.shutdown()
                except (RuntimeError, OSError) as exc:
                    sys.stderr.write(f"mt5.shutdown warning: {exc}\n")
                self._selected_symbols.clear()
                self._symbol_points.clear()
            is_portable = is_portable_terminal(path)
            if not mt5.initialize(path=path, portable=is_portable):
                err = mt5.last_error()
                raise _WorkerFault("source_unavailable", f"mt5_initialize_failed:{err}")
            self.connected_path = norm
        term = mt5.terminal_info()
        acct = mt5.account_info()
        if term is None or acct is None:
            self._disconnect_local()
            if find_running_terminal_pid(path) is None:
                raise _WorkerFault("local_program_off", "mt5_not_running")
            raise _WorkerFault("source_unavailable", "mt5_not_logged_in")
        return {
            "pid": pid,
            "terminal": {
                "company": getattr(term, "company", ""),
                "name": getattr(term, "name", "MetaTrader 5"),
                "build": int(getattr(term, "build", 0) or 0),
                "maxbars": int(getattr(term, "maxbars", 100000) or 100000),
                "connected": bool(getattr(term, "connected", False)),
                "tradeAllowed": bool(getattr(term, "trade_allowed", False)),
            },
            "account": {
                "server": str(getattr(acct, "server", "") or ""),
                "login": int(getattr(acct, "login", 0) or 0),
                "currency": str(getattr(acct, "currency", "USD") or "USD"),
                "leverage": int(getattr(acct, "leverage", 1) or 1),
                "company": str(getattr(acct, "company", "") or ""),
                "tradeMode": int(getattr(acct, "trade_mode", 0) or 0),
            },
        }

    def symbols(self, path: str) -> dict[str, Any]:
        info = self.ensure_connected(path)
        mt5 = self._import_mt5()
        items = mt5.symbols_get()
        if items is None:
            return {**info, "symbols": []}
        out = []
        for s in items:
            raw_r3 = getattr(s, "swap_rollover3days", None)
            raw_mh = getattr(s, "margin_hedged", None)
            out.append({
                "name": str(s.name),
                "path": str(getattr(s, "path", "") or ""),
                "description": str(getattr(s, "description", "") or ""),
                "digits": int(getattr(s, "digits", 5) or 0),
                "point": float(getattr(s, "point", 0.0) or 0.0),
                "contractSize": float(getattr(s, "trade_contract_size", 1.0) or 1.0),
                "tickSize": float(getattr(s, "trade_tick_size", 0.0) or getattr(s, "point", 0.0) or 0.0),
                "tickValue": float(getattr(s, "trade_tick_value", 0.0) or 0.0),
                "volumeMin": float(getattr(s, "volume_min", 0.01) or 0.01),
                "volumeStep": float(getattr(s, "volume_step", 0.01) or 0.01),
                "volumeMax": float(getattr(s, "volume_max", 100.0) or 100.0),
                "currencyBase": str(getattr(s, "currency_base", "") or ""),
                "currencyProfit": str(getattr(s, "currency_profit", "") or ""),
                "currencyMargin": str(getattr(s, "currency_margin", "") or ""),
                "calcMode": int(getattr(s, "trade_calc_mode", 0) or 0),
                "swapMode": int(getattr(s, "swap_mode", 0) or 0),
                "swapLong": float(getattr(s, "swap_long", 0.0) or 0.0),
                "swapShort": float(getattr(s, "swap_short", 0.0) or 0.0),
                "swapRollover3Days": 3 if raw_r3 is None else int(raw_r3),
                "marginInitial": float(getattr(s, "margin_initial", 0.0) or 0.0),
                "marginMaintenance": float(getattr(s, "margin_maintenance", 0.0) or 0.0),
                "marginHedged": None if raw_mh is None else float(raw_mh),
                "spread": int(getattr(s, "spread", 0) or 0),
                "spreadFloat": bool(getattr(s, "spread_float", True)),
                "stopsLevel": int(getattr(s, "trade_stops_level", 0) or 0),
                "chartMode": int(getattr(s, "chart_mode", 0) or 0),
                "tradeMode": int(getattr(s, "trade_mode", 0) or 0),
                "visible": bool(getattr(s, "visible", False)),
            })
        return {**info, "symbols": out}

    def rates_range(self, path: str, symbol: str, timeframe: str, start_sec: int, end_sec: int) -> dict[str, Any]:
        self.ensure_connected(path)
        mt5 = self._import_mt5()
        tf_map = {
            "1m": mt5.TIMEFRAME_M1, "2m": mt5.TIMEFRAME_M2, "3m": mt5.TIMEFRAME_M3,
            "5m": mt5.TIMEFRAME_M5, "15m": mt5.TIMEFRAME_M15, "30m": mt5.TIMEFRAME_M30,
            "1h": mt5.TIMEFRAME_H1, "2h": mt5.TIMEFRAME_H2, "4h": mt5.TIMEFRAME_H4,
            "6h": mt5.TIMEFRAME_H6, "8h": mt5.TIMEFRAME_H8, "12h": mt5.TIMEFRAME_H12,
            "1d": mt5.TIMEFRAME_D1,
        }
        tf_code = tf_map.get(timeframe)
        if tf_code is None:
            raise _WorkerFault("unsupported", f"unsupported_timeframe:{timeframe}")
        self._select_symbol(mt5, symbol)
        point = self._symbol_point(mt5, symbol)
        dt_from = datetime.fromtimestamp(max(start_sec, 0), tz=UTC)
        dt_to = datetime.fromtimestamp(max(end_sec, 0), tz=UTC)
        rates = mt5.copy_rates_range(symbol, tf_code, dt_from, dt_to)
        if rates is None or len(rates) == 0:
            return {"rows": [], "point": point}
        names = getattr(rates.dtype, "names", None) or ()
        has_spread = "spread" in names
        rows = [
            [int(r["time"]), float(r["open"]), float(r["high"]), float(r["low"]),
             float(r["close"]), float(r["tick_volume"]), float(r["real_volume"]),
             int(r["spread"]) if has_spread else 0]
            for r in rates
        ]
        return {"rows": rows, "point": point}

    def ticks_range(
        self, path: str, symbol: str, start_sec: int, end_sec: int, *, out_dir: str | None = None
    ) -> dict[str, Any]:
        self.ensure_connected(path)
        mt5 = self._import_mt5()
        self._select_symbol(mt5, symbol)
        dt_from = datetime.fromtimestamp(max(start_sec, 0), tz=UTC)
        dt_to = datetime.fromtimestamp(max(end_sec, 0), tz=UTC)
        ticks = mt5.copy_ticks_range(symbol, dt_from, dt_to, mt5.COPY_TICKS_ALL)
        if ticks is None or len(ticks) == 0:
            if out_dir:
                return {"parquetPath": None, "rows": 0}
            return {"time_msc": [], "bid": [], "ask": [], "flags": []}
        if out_dir:
            return _write_ticks_parquet(out_dir, "mt5_ticks", {
                "time_msc": ticks["time_msc"].astype("int64"),
                "bid": ticks["bid"].astype("float64"),
                "ask": ticks["ask"].astype("float64"),
                "flags": ticks["flags"].astype("int32"),
            })
        return {
            "time_msc": ticks["time_msc"].astype("int64").tolist(),
            "bid": ticks["bid"].astype("float64").tolist(),
            "ask": ticks["ask"].astype("float64").tolist(),
            "flags": ticks["flags"].astype("int32").tolist(),
        }

    def trades_range(
        self, path: str, symbol: str, start_sec: int, end_sec: int, *, out_dir: str | None = None
    ) -> dict[str, Any]:
        """Fetch real exchange trade ticks (``COPY_TICKS_TRADE`` with BUY/SELL flags and real volume)."""
        self.ensure_connected(path)
        mt5 = self._import_mt5()
        self._select_symbol(mt5, symbol)
        dt_from = datetime.fromtimestamp(max(start_sec, 0), tz=UTC)
        dt_to = datetime.fromtimestamp(max(end_sec, 0), tz=UTC)
        ticks = mt5.copy_ticks_range(symbol, dt_from, dt_to, mt5.COPY_TICKS_TRADE)
        if ticks is None or len(ticks) == 0:
            if out_dir:
                return {"parquetPath": None, "rows": 0}
            return {"time_msc": [], "last": [], "volume": [], "flags": []}
        names = getattr(ticks.dtype, "names", None) or ()
        vol_real = ticks["volume_real"].astype("float64") if "volume_real" in names else ticks["volume"].astype("float64")
        vol_int = ticks["volume"].astype("float64") if "volume" in names else vol_real
        if out_dir:
            import numpy as np
            vol_arr = np.where(vol_real > 0, vol_real, vol_int).astype("float64")
            return _write_ticks_parquet(out_dir, "mt5_trades", {
                "time_msc": ticks["time_msc"].astype("int64"),
                "last": ticks["last"].astype("float64"),
                "volume": vol_arr,
                "flags": ticks["flags"].astype("int32"),
            })
        volumes = [float(vr if vr > 0 else vi) for vr, vi in zip(vol_real.tolist(), vol_int.tolist(), strict=True)]
        return {
            "time_msc": ticks["time_msc"].astype("int64").tolist(),
            "last": ticks["last"].astype("float64").tolist(),
            "volume": volumes,
            "flags": ticks["flags"].astype("int32").tolist(),
        }

    def rates_last(self, path: str, symbol: str, timeframe: str, count: int = 2) -> dict[str, Any]:
        """Fetch the most recent ``count`` bars including real ``tick_volume`` and ``real_volume``."""
        info = self.ensure_connected(path)
        connected = info["terminal"]["connected"]
        mt5 = self._import_mt5()
        tf_map = {
            "1m": mt5.TIMEFRAME_M1, "2m": mt5.TIMEFRAME_M2, "3m": mt5.TIMEFRAME_M3,
            "5m": mt5.TIMEFRAME_M5, "15m": mt5.TIMEFRAME_M15, "30m": mt5.TIMEFRAME_M30,
            "1h": mt5.TIMEFRAME_H1, "2h": mt5.TIMEFRAME_H2, "4h": mt5.TIMEFRAME_H4,
            "6h": mt5.TIMEFRAME_H6, "8h": mt5.TIMEFRAME_H8, "12h": mt5.TIMEFRAME_H12,
            "1d": mt5.TIMEFRAME_D1,
        }
        tf_code = tf_map.get(timeframe)
        if tf_code is None:
            raise _WorkerFault("unsupported", f"unsupported_timeframe:{timeframe}")
        self._select_symbol(mt5, symbol)
        point = self._symbol_point(mt5, symbol)
        rates = mt5.copy_rates_from_pos(symbol, tf_code, 0, max(1, int(count)))
        if rates is None or len(rates) == 0:
            if rates is None:
                self._selected_symbols.discard(symbol)
            return {"rows": [], "connected": connected, "point": point}
        names = getattr(rates.dtype, "names", None) or ()
        has_spread = "spread" in names
        rows = [
            [int(r["time"]), float(r["open"]), float(r["high"]), float(r["low"]),
             float(r["close"]), float(r["tick_volume"]), float(r["real_volume"]),
             int(r["spread"]) if has_spread else 0]
            for r in rates
        ]
        return {"rows": rows, "connected": connected, "point": point}

    def ticks_from(self, path: str, symbol: str, from_msc: int, count: int = 5000) -> dict[str, Any]:
        """Fetch incremental trade ticks starting from ``from_msc`` using ``copy_ticks_from``."""
        info = self.ensure_connected(path)
        connected = info["terminal"]["connected"]
        mt5 = self._import_mt5()
        self._select_symbol(mt5, symbol)
        dt_from = datetime.fromtimestamp(max(int(from_msc), 0) / 1000.0, tz=UTC)
        ticks = mt5.copy_ticks_from(symbol, dt_from, max(1, min(int(count), 100_000)), mt5.COPY_TICKS_TRADE)
        if ticks is None or len(ticks) == 0:
            if ticks is None:
                self._selected_symbols.discard(symbol)
            return {"time_msc": [], "last": [], "volume": [], "flags": [], "connected": connected}
        names = getattr(ticks.dtype, "names", None) or ()
        vol_real = ticks["volume_real"].astype("float64") if "volume_real" in names else ticks["volume"].astype("float64")
        vol_int = ticks["volume"].astype("float64") if "volume" in names else vol_real
        volumes = [float(vr if vr > 0 else vi) for vr, vi in zip(vol_real.tolist(), vol_int.tolist(), strict=True)]
        return {
            "time_msc": ticks["time_msc"].astype("int64").tolist(),
            "last": ticks["last"].astype("float64").tolist(),
            "volume": volumes,
            "flags": ticks["flags"].astype("int32").tolist(),
            "connected": connected,
        }

    def ticks_last(self, path: str, symbols: list[str]) -> dict[str, Any]:
        info = self.ensure_connected(path)
        connected = info["terminal"]["connected"]
        mt5 = self._import_mt5()
        out: dict[str, Any] = {}
        for sym in symbols:
            self._select_symbol(mt5, sym)
            tick = mt5.symbol_info_tick(sym)
            if tick is None:
                self._selected_symbols.discard(sym)
                out[sym] = None
            else:
                out[sym] = {
                    "time_msc": int(getattr(tick, "time_msc", 0) or int(getattr(tick, "time", 0)) * 1000),
                    "bid": float(getattr(tick, "bid", 0.0) or 0.0),
                    "ask": float(getattr(tick, "ask", 0.0) or 0.0),
                    "last": float(getattr(tick, "last", 0.0) or 0.0),
                    "volume": float(getattr(tick, "volume_real", 0.0) or getattr(tick, "volume", 0.0) or 0.0),
                    "flags": int(getattr(tick, "flags", 0) or 0),
                }
        return {"ticks": out, "connected": connected}

    def shutdown(self) -> dict[str, Any]:
        self._disconnect_local()
        return {"ok": True}


def _write_ticks_parquet(out_dir: str, prefix: str, columns: dict[str, Any]) -> dict[str, Any]:
    """Write bulk tick arrays to a temporary Parquet file so large days never overflow the 64 MiB JSON IPC pipe."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    target_dir = Path(out_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    out_path = target_dir / f"{prefix}_{os.getpid()}_{uuid.uuid4().hex[:12]}.parquet"
    table = pa.table({name: pa.array(arr) for name, arr in columns.items()})
    pq.write_table(table, out_path, compression="snappy")
    return {"parquetPath": str(out_path), "rows": int(table.num_rows)}


class _WorkerFault(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _handle(state: _WorkerState, req: dict[str, Any]) -> dict[str, Any]:
    op = req.get("op")
    if op == "discover":
        return {"terminals": discover_terminals()}
    if op == "connect":
        return state.ensure_connected(req["path"])
    if op == "symbols":
        return state.symbols(req["path"])
    if op == "rates_range":
        return state.rates_range(req["path"], req["symbol"], req["timeframe"], int(req["start"]), int(req["end"]))
    if op == "rates_last":
        return state.rates_last(req["path"], req["symbol"], req["timeframe"], int(req.get("count", 2)))
    if op == "ticks_range":
        return state.ticks_range(
            req["path"], req["symbol"], int(req["start"]), int(req["end"]), out_dir=req.get("out_dir")
        )
    if op == "trades_range":
        return state.trades_range(
            req["path"], req["symbol"], int(req["start"]), int(req["end"]), out_dir=req.get("out_dir")
        )
    if op == "ticks_from":
        return state.ticks_from(req["path"], req["symbol"], int(req["from_msc"]), int(req.get("count", 5000)))
    if op == "ticks_last":
        return state.ticks_last(req["path"], list(req["symbols"]))
    if op == "shutdown":
        return state.shutdown()
    raise _WorkerFault("invalid_input", f"unknown_op:{op}")


def main() -> None:
    state = _WorkerState()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        req_id = None
        try:
            req = json.loads(line)
            req_id = req.get("id")
            result = _handle(state, req)
            reply = {"id": req_id, "ok": True, "result": result}
        except _WorkerFault as exc:
            reply = {"id": req_id, "ok": False, "code": exc.code, "message": exc.message}
        except Exception as exc:  # noqa: BLE001
            reply = {"id": req_id, "ok": False, "code": "source_unavailable", "message": str(exc)}
        sys.stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
        sys.stdout.flush()
        if req_id is not None and isinstance(reply.get("result"), dict) and req.get("op") == "shutdown":
            break


if __name__ == "__main__":
    main()
