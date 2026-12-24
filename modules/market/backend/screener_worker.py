"""Isolated Python screener worker subprocess.

Spawned by Market via ``talyx_sdk.jobs.spawn`` WITHOUT ``allow_breakaway``, so a timeout or
cancellation kills the worker and any child process cleanly without affecting Market's main
process.

Protocol (JSON lines over stdin/stdout):
- Worker emits ``{"op": "ready"}`` once after importing numpy and TA helpers.
- Request: ``{"id": <int>, "bundleDir": "<path>", "script": "<python source>", "scriptPath": "<opt>"}``
- Reply:   ``{"id": <int>, "ok": true, "matched": [...], "extra": {...}, "elapsedMs": <float>}``
       or  ``{"id": <int>, "ok": false, "error": "<msg>", "line": <int|null>}``
"""

from __future__ import annotations

import json
import sys
import time
import traceback
from pathlib import Path
from typing import Any

import numpy as np

from . import ta_vec as ta


class _TaNamespace:
    sma = staticmethod(ta.sma)
    ema = staticmethod(ta.ema)
    rma = staticmethod(ta.rma)
    rsi = staticmethod(ta.rsi)
    macd = staticmethod(ta.macd)
    atr = staticmethod(ta.atr)
    bbands = staticmethod(ta.bbands)
    stdev = staticmethod(ta.stdev)
    highest = staticmethod(ta.highest)
    lowest = staticmethod(ta.lowest)
    sum = staticmethod(ta.rolling_sum)
    shift = staticmethod(ta.shift)
    pct_change = staticmethod(ta.pct_change)
    change = staticmethod(ta.pct_change)
    diff = staticmethod(ta.diff)
    rank = staticmethod(ta.rank_pct)


class InstrumentView:
    """Lightweight per-instrument view passed in ``m.instruments`` for stateful Python screens."""

    __slots__ = ("_m", "_i", "_s", "_fin")

    def __init__(self, m: MarketView, index: int):
        self._m = m
        self._i = index
        length = int(m.lengths[index])
        self._s = slice(m._cols - length, m._cols) if length > 0 else slice(0, 0)
        self._fin: dict[str, float] | None = None

    @property
    def instrumentId(self) -> str:
        return self._m.instrument_ids[self._i]

    @property
    def symbol(self) -> str:
        return self._m.symbols[self._i]

    @property
    def name(self) -> str:
        return self._m.names[self._i]

    @property
    def venueId(self) -> str:
        return self._m.venues[self._i]

    @property
    def industry(self) -> str:
        return self._m.industries[self._i]

    @property
    def open(self) -> np.ndarray:
        return self._m.open[self._i, self._s]

    @property
    def high(self) -> np.ndarray:
        return self._m.high[self._i, self._s]

    @property
    def low(self) -> np.ndarray:
        return self._m.low[self._i, self._s]

    @property
    def close(self) -> np.ndarray:
        return self._m.close[self._i, self._s]

    @property
    def volume(self) -> np.ndarray:
        return self._m.volume[self._i, self._s]

    @property
    def turnover(self) -> np.ndarray:
        return self._m.turnover[self._i, self._s]

    @property
    def buyVolume(self) -> np.ndarray:
        return self._m.buy_volume[self._i, self._s]

    @property
    def sellVolume(self) -> np.ndarray:
        return self._m.sell_volume[self._i, self._s]

    @property
    def delta(self) -> np.ndarray:
        return self._m.delta[self._i, self._s]

    @property
    def poc(self) -> np.ndarray:
        return self._m.poc[self._i, self._s]

    @property
    def raw_open(self) -> np.ndarray:
        return self._m.raw_open[self._i, self._s]

    @property
    def raw_high(self) -> np.ndarray:
        return self._m.raw_high[self._i, self._s]

    @property
    def raw_low(self) -> np.ndarray:
        return self._m.raw_low[self._i, self._s]

    @property
    def raw_close(self) -> np.ndarray:
        return self._m.raw_close[self._i, self._s]

    @property
    def limit_up(self) -> np.ndarray:
        return self._m.limit_up[self._i, self._s]

    @property
    def limit_down(self) -> np.ndarray:
        return self._m.limit_down[self._i, self._s]

    @property
    def financials(self) -> dict[str, float]:
        if self._fin is None:
            self._fin = {k: float(arr[self._i]) for k, arr in self._m.financials.items()}
        return self._fin

    def __getattr__(self, key: str) -> Any:
        snap = self._m.snapshot
        if key in snap:
            val = snap[key][self._i]
            return val.item() if hasattr(val, "item") else val
        if key in self._m.financials:
            return float(self._m.financials[key][self._i])
        raise AttributeError(key)


class MarketView:
    """Whole-scope market data object passed into a Python screen's ``screen(m)`` function."""

    def __init__(self, bundle_dir: Path):
        self._bundle_dir = bundle_dir
        meta = json.loads((bundle_dir / "meta.json").read_text(encoding="utf-8"))
        self.instrument_ids: list[str] = meta["instrumentIds"]
        self.symbols: list[str] = meta["symbols"]
        self.names: list[str] = meta["names"]
        self.venues: list[str] = meta["venues"]
        self.industries: list[str] = meta["industries"]
        self.n = len(self.instrument_ids)
        self._cols = int(meta["cols"])
        self._shape = (self.n, self._cols)
        self.lengths: np.ndarray = _load_npy(bundle_dir / "lengths.npy", (self.n,), np.int32)
        self._cache: dict[str, np.ndarray] = {}
        self.financials: dict[str, np.ndarray] = {}
        for name, filename in (meta.get("financialFiles") or {}).items():
            self.financials[name] = _load_npy(bundle_dir / filename, (self.n,), np.float64)
        self.snapshot: dict[str, np.ndarray] = {}
        for name, filename in (meta.get("snapshotFiles") or {}).items():
            self.snapshot[name] = _load_npy(bundle_dir / filename, (self.n,), np.float64)
        self.ta = _TaNamespace()
        self._instruments: list[InstrumentView] | None = None

    def _field(self, filename: str) -> np.ndarray:
        arr = self._cache.get(filename)
        if arr is None:
            arr = _load_npy(self._bundle_dir / filename, self._shape, np.float64)
            self._cache[filename] = arr
        return arr

    @property
    def open(self) -> np.ndarray:
        return self._field("open.npy")

    @property
    def high(self) -> np.ndarray:
        return self._field("high.npy")

    @property
    def low(self) -> np.ndarray:
        return self._field("low.npy")

    @property
    def close(self) -> np.ndarray:
        return self._field("close.npy")

    @property
    def volume(self) -> np.ndarray:
        return self._field("volume.npy")

    @property
    def turnover(self) -> np.ndarray:
        return self._field("turnover.npy")

    @property
    def buy_volume(self) -> np.ndarray:
        return self._field("buyVolume.npy")

    @property
    def sell_volume(self) -> np.ndarray:
        return self._field("sellVolume.npy")

    @property
    def delta(self) -> np.ndarray:
        return self._field("delta.npy")

    @property
    def poc(self) -> np.ndarray:
        return self._field("poc.npy")

    @property
    def raw_open(self) -> np.ndarray:
        return self._field("raw_open.npy")

    @property
    def raw_high(self) -> np.ndarray:
        return self._field("raw_high.npy")

    @property
    def raw_low(self) -> np.ndarray:
        return self._field("raw_low.npy")

    @property
    def raw_close(self) -> np.ndarray:
        return self._field("raw_close.npy")

    @property
    def limit_up(self) -> np.ndarray:
        return self._field("limit_up.npy")

    @property
    def limit_down(self) -> np.ndarray:
        return self._field("limit_down.npy")

    @property
    def instruments(self) -> list[InstrumentView]:
        if self._instruments is None:
            self._instruments = [InstrumentView(self, i) for i in range(self.n)]
        return self._instruments


def _load_npy(path: Path, shape: tuple[int, ...], dtype) -> np.ndarray:
    if path.is_file():
        # Read into memory and close the file handle immediately so Windows never blocks tmp/screener cleanup.
        with path.open("rb") as fp:
            return np.load(fp, allow_pickle=False)
    return np.full(shape, np.nan if dtype is np.float64 else 0, dtype=dtype)


def _normalize_result(raw: Any, m: MarketView) -> tuple[list[str], dict[str, dict[str, Any]]]:
    extra: dict[str, dict[str, Any]] = {}
    if raw is None:
        return [], extra
    if isinstance(raw, np.ndarray):
        if raw.dtype == np.bool_ and len(raw) == m.n:
            idx = np.flatnonzero(raw)
            return [m.instrument_ids[int(i)] for i in idx], extra
        raw = raw.tolist()
    if not isinstance(raw, (list, tuple, set)):
        raise TypeError("screen(m) must return a list of instruments, ids/symbols, dicts, or a boolean mask")
    if isinstance(raw, (list, tuple)) and raw and all(isinstance(x, (bool, np.bool_)) for x in raw):
        if len(raw) != m.n:
            raise TypeError(f"screen(m) boolean mask length ({len(raw)}) must match len(m.instruments) ({m.n})")
        return [m.instrument_ids[i] for i, flag in enumerate(raw) if bool(flag)], extra
    sym_to_id = {sym: iid for sym, iid in zip(m.symbols, m.instrument_ids, strict=True)}
    valid_ids = set(m.instrument_ids)
    matched: list[str] = []
    seen: set[str] = set()
    for item in raw:
        iid: str | None = None
        if isinstance(item, (bool, np.bool_)):
            raise TypeError("screen(m) items cannot be bool unless returning a full-length boolean mask")
        if isinstance(item, InstrumentView):
            iid = item.instrumentId
        elif isinstance(item, str):
            iid = item if item in valid_ids else sym_to_id.get(item)
        elif isinstance(item, (int, np.integer)):
            idx = int(item)
            if 0 <= idx < m.n:
                iid = m.instrument_ids[idx]
        elif isinstance(item, dict):
            cand = item.get("instrumentId") or item.get("symbol")
            if isinstance(cand, str):
                iid = cand if cand in valid_ids else sym_to_id.get(cand)
            if iid and isinstance(item.get("columns"), dict):
                extra[iid] = {str(k): _json_safe(v) for k, v in item["columns"].items()}
            elif iid and "score" in item:
                extra[iid] = {"score": _json_safe(item["score"])}
        if iid and iid not in seen:
            seen.add(iid)
            matched.append(iid)
    return matched, extra


def _json_safe(val: Any) -> Any:
    if isinstance(val, (np.bool_, bool)):
        return bool(val)
    if isinstance(val, (np.floating, float)):
        f = float(val)
        return None if (f != f or abs(f) == float("inf")) else round(f, 6)
    if isinstance(val, (np.integer, int)):
        return int(val)
    return val


def _run_request(req: dict[str, Any]) -> dict[str, Any]:
    req_id = req["id"]
    t0 = time.perf_counter()
    try:
        bundle_dir = Path(req["bundleDir"])
        source = str(req["script"])
        filename = str(req.get("scriptPath") or "<screen>")
        m = MarketView(bundle_dir)
        namespace: dict[str, Any] = {"np": np, "ta": m.ta}
        code = compile(source, filename, "exec")
        exec(code, namespace)  # noqa: S102 -- user-authored screen script in isolated worker subprocess
        fn = namespace.get("screen")
        if not callable(fn):
            return {"id": req_id, "ok": False, "error": "Script must define a callable screen(m) function", "line": None}
        result = fn(m)
        matched, extra = _normalize_result(result, m)
        m._cache.clear()
        return {
            "id": req_id,
            "ok": True,
            "matched": matched,
            "extra": extra,
            "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 2),
        }
    except BaseException as exc:  # noqa: BLE001 -- worker boundary catches user script errors cleanly
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        line = getattr(exc, "lineno", None)
        if line is None:
            tb = traceback.extract_tb(exc.__traceback__)
            for frame in reversed(tb):
                if frame.filename == str(req.get("scriptPath") or "<screen>"):
                    line = frame.lineno
                    break
        return {
            "id": req_id,
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "line": line,
        }


def main() -> None:
    sys.stdout.write(json.dumps({"op": "ready"}) + "\n")
    sys.stdout.flush()
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        req = json.loads(line)
        if req.get("op") == "shutdown":
            break
        reply = _run_request(req)
        sys.stdout.write(json.dumps(reply, separators=(",", ":"), allow_nan=False) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
