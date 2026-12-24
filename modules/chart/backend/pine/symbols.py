"""Pure stdlib helpers shared by host-side Chart modules and the Pine worker subprocess.

Kept separate from ``feed.py`` and ``worker.py`` so host-side modules (such as ``indicators.py``
and ``orderflow.py``) never pull in ``pynecore`` or install ``PyneImportHook`` into the Host
process.
"""
from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path

SKIP_PROJECT_DIRS: frozenset[str] = frozenset({
    "__pycache__",
    ".venv",
    "venv",
    ".git",
    "node_modules",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "dist",
    "build",
})


TRANSIENT_WINERRORS: frozenset[int] = frozenset({5, 32, 33})  # ACCESS_DENIED/DELETE_PENDING, SHARING_VIOLATION, LOCK_VIOLATION


def is_transient_io_error(error: OSError) -> bool:
    """Return True for retryable Windows file-sharing/delete-pending errors."""
    return isinstance(error, PermissionError) or getattr(error, "winerror", None) in TRANSIENT_WINERRORS


def iter_project_py_files(root: Path) -> list[Path]:
    """Return sorted ``.py`` files under ``root``, pruning virtualenv/cache/build subtrees up front."""
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(name for name in dirnames if name.lower() not in SKIP_PROJECT_DIRS)
        base = Path(dirpath)
        for filename in sorted(filenames):
            if filename.endswith(".py"):
                found.append(base / filename)
    found.sort()
    return found


def sec_key(scope: str, symbol: str, timeframe: str) -> str:
    """Canonical worker-local key for a ``request.security`` feed."""
    return f"{scope}\x1e{symbol}@{timeframe}" if scope else f"{symbol}@{timeframe}"

# Standard TradingView Pine ``color.*`` named constants (exact match to ``pynecore.lib.color``).
PINE_NAMED_COLORS: dict[str, str] = {
    "aqua": "#00BCD4FF",
    "black": "#363A45FF",
    "blue": "#2962FFFF",
    "fuchsia": "#E040FBFF",
    "gray": "#787B86FF",
    "green": "#4CAF50FF",
    "lime": "#00E676FF",
    "maroon": "#880E4FFF",
    "navy": "#311B92FF",
    "olive": "#808000FF",
    "orange": "#FF9800FF",
    "purple": "#9C27B0FF",
    "red": "#F23645FF",
    "silver": "#B2B5BEFF",
    "teal": "#089981FF",
    "white": "#FFFFFFFF",
    "yellow": "#FDD835FF",
}


def color_param(value) -> str:
    """A colour param as PyneCore's ``Color(text)`` reads it, ``#RRGGBBAA``, from what an AI or a setting may write:
    hex with 3, 4, 6 or 8 digits (``Color`` reads #F00 as a number, nearly black), a Pine colour (``red``,
    ``color.red``) or CSS ``rgb(...)``/``rgba(...)``."""
    text = value.strip() if isinstance(value, str) else ""
    if text.isidentifier() or text.startswith("color."):
        named = PINE_NAMED_COLORS.get(text.removeprefix("color."))
        if named is not None:
            return named
    if text.lower().startswith(("rgb(", "rgba(")) and text.endswith(")"):
        parts = [part.strip() for part in text[text.index("(") + 1:-1].split(",")]
        if len(parts) in (3, 4):
            red, green, blue = (round(float(part)) for part in parts[:3])
            alpha = round(float(parts[3]) * 255) if len(parts) == 4 else 255
            if all(0 <= channel <= 255 for channel in (red, green, blue, alpha)):
                return f"#{red:02X}{green:02X}{blue:02X}{alpha:02X}"
    digits = text.removeprefix("#")
    if len(digits) not in (3, 4, 6, 8) or any(digit not in "0123456789abcdefABCDEF" for digit in digits):
        raise ValueError(f"{value!r} is not a colour")
    if len(digits) <= 4:
        digits = "".join(digit * 2 for digit in digits)
    return "#" + digits.upper().ljust(8, "F")


def split_symbol(symbol: str) -> tuple[str, str]:
    """Split a canonical Pine tickerid into ``(prefix, ticker)``.

    Strips any ``@<provider>/<key>`` derived suffix before splitting on ``:`` so
    stock tickers (``US:AAPL``), crypto derivatives (``BINANCE:BTC/USDT:USDT``),
    broker gateways (``<gateway>:<server>:<symbol>``), and global derived symbols
    (``@<provider>/<key>``) are never mis-split.
    """
    base, at, suffix = symbol.partition("@")
    tail = f"{at}{suffix}" if at else ""
    if not base:
        return "", symbol
    if ":" not in base:
        return "", f"{base}{tail}"
    if base.count(":") >= 2:
        parts = base.split(":", 2)
        if "/" not in parts[1]:
            return f"{parts[0]}:{parts[1]}", f"{parts[2]}{tail}"
    prefix, _, ticker = base.partition(":")
    return prefix, f"{ticker}{tail}"


def _feed_stem(symbol: str, timeframe: str, scope: str = "") -> str:
    """Lossless collision-free cache filename stem for ``(scope, symbol, timeframe)``.

    A readable ASCII prefix aids debugging while a 64-bit SHA-256 suffix eliminates punctuation/case
    collisions (e.g. ``XAUUSD.cn`` vs ``XAUUSD_cn``, ``BTC/USDT`` vs ``BTC-USDT``) and isolates
    per-window historical scopes from live shared feeds.
    """
    key_input = f"{scope}\x00{symbol}\x00{timeframe}" if scope else f"{symbol}\x00{timeframe}"
    digest = hashlib.sha256(key_input.encode()).hexdigest()[:16]
    safe = re.sub(r"[^A-Za-z0-9]+", "_", f"{symbol}_{timeframe}").strip("_")[:48]
    return f"{safe}_{digest}" if safe else digest


def feed_file(directory: str | Path, symbol: str, timeframe: str, scope: str = "", *, gen: int = 0) -> Path:
    stem = _feed_stem(symbol, timeframe, scope)
    suffix = f".g{gen}.jsonl" if gen > 0 else ".jsonl"
    return Path(directory) / f"{stem}{suffix}"


def forming_file(directory: str | Path, symbol: str, timeframe: str, scope: str = "", *, gen: int = 0) -> Path:
    stem = _feed_stem(symbol, timeframe, scope)
    suffix = f".g{gen}.forming.json" if gen > 0 else ".forming.json"
    return Path(directory) / f"{stem}{suffix}"


def crash_file(directory: str | Path, token: str, sec_id: str) -> Path:
    safe_tok = re.sub(r"[^A-Za-z0-9._-]+", "_", token).strip("_")[:64] or "run"
    safe_sid = re.sub(r"[^A-Za-z0-9._-]+", "_", sec_id).strip("_")[:64] or "sec"
    return Path(directory) / f"{safe_tok}__{safe_sid}.json"


def row_line(kind: str, bar: dict) -> list:
    volume = bar["volume"]
    return [kind, bar["time"], bar["closeTime"], bar["open"], bar["high"], bar["low"], bar["close"],
            None if volume is None else volume]
