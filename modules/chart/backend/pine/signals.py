"""External signals bridge for PyneCore indicator scripts (non-@pyne module).

Injected into ``pynecore.lib.signals`` and ``sys.modules["pynecore.lib.signals"]`` by the
Pine worker at startup so scripts write ``from pynecore.lib import signals`` and call:

- ``signals.events(channel)`` -> ``list[dict]`` attributed to the current bar
- ``signals.status(channel)`` -> ``"ok" | "disabled" | "deleted" | "reconnecting" | "error" | "empty"``
- ``signals.field(event, *keys, default="")`` -> first non-empty payload value
- ``signals.num(event, *keys)`` -> float value or ``na(float)``
- ``signals.matches_symbol(raw_symbol, loose=True)`` -> symbol matcher against chart ``syminfo``

Kept free of top-level ``pynecore`` imports so Chart's backend process can import static
analysis and attribution helpers without loading PyneCore or installing ``PyneImportHook``.
"""
from __future__ import annotations

import ast
import bisect
import math
import re
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_local = threading.local()
_uses_cache: dict[str, bool] = {}
_literals_cache: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {}
_lib: Any = None
_na_float: Any = None

_VALID_STATUSES = frozenset({"ok", "disabled", "deleted", "not_found", "reconnecting", "error", "empty"})
_PERP_SUFFIXES = (".P", "-PERP", "_PERP", "-SWAP", "_SWAP", "PERP")
_EQUITY_EXCHANGE_SUFFIX_RE = re.compile(r"\.(TWO|SH|SZ|BJ|HK|US|SS|TW|T|L|DE|TO|AX|SI)$", re.IGNORECASE)
_EQUITY_SUFFIX_ALIASES = {"SS": "SH"}
_SIGNALS_RE = re.compile(
    r"\b(?:pynecore\.lib\.signals|signals\.(?:events|status|channel_name|field|num|matches_symbol))\b"
    r"|\.\bsignal_channel\b"
    r"|from\s+pynecore\.lib\s+import\b[^\n]*\bsignals\b",
)

# Market prefix synonyms -> (canonical_market, inferred_exchange_suffix).
# Exchange suffix inference prevents cross-exchange collisions like SSE:000001 matching CN:000001.SZ.
_PREFIX_MARKET_SUFFIX: dict[str, tuple[str, str]] = {
    "NASDAQ": ("US", ""),
    "NYSE": ("US", ""),
    "AMEX": ("US", ""),
    "ARCA": ("US", ""),
    "BATS": ("US", ""),
    "NYSEARCA": ("US", ""),
    "US": ("US", ""),
    "SSE": ("CN", "SH"),
    "SH": ("CN", "SH"),
    "SS": ("CN", "SH"),
    "XSHG": ("CN", "SH"),
    "SZSE": ("CN", "SZ"),
    "SZ": ("CN", "SZ"),
    "XSHE": ("CN", "SZ"),
    "BSE": ("CN", "BJ"),
    "BJ": ("CN", "BJ"),
    "CN": ("CN", ""),
    "HKEX": ("HK", "HK"),
    "HKG": ("HK", "HK"),
    "SEHK": ("HK", "HK"),
    "XHKG": ("HK", "HK"),
    "HK": ("HK", "HK"),
    "TWSE": ("TW", "TW"),
    "TPE": ("TW", "TW"),
    "XTAI": ("TW", "TW"),
    "TPEX": ("TW", "TWO"),
    "TW": ("TW", ""),
}
_FX_LOOSE_PREFIXES = frozenset({"OANDA", "FXCM", "FOREXCOM", "IDC", "TVC", "FX"})
_XBT_QUOTES = frozenset({"USD", "USDT", "USDC", "EUR", "GBP", "JPY", "CAD", "CHF", "AUD", "BUSD"})
_DELIVERY_SEP_DATE_RE = re.compile(r"[-_](\d{6}|\d{8}|\d{1,2}[A-Z]{3}\d{2})$")
_DELIVERY_BARE_DATE_RE = re.compile(r"^([A-Z0-9]*[A-Z]{3,})(\d{6})$")
_MT5_MULTI_DOT_SUFFIX_RE = re.compile(
    r"\.(?:pro|raw|ecn|std|stp|micro|mini|cent|cash|spot|cfd|fx|sb|lm|zero|prime|vip|plus|demo|live|real|acc|ux|ldn|nyc)$",
    re.IGNORECASE,
)
_MT5_SINGLE_DOT_SUFFIX_RE = re.compile(r"^([A-Za-z0-9]+)\.([A-Za-z])$")
_MT5_TRAILING_WORD_RE = re.compile(r"^([A-Z]{6})(?:micro|mini|cent|pro|raw|ecn|std|stp|cash)$", re.IGNORECASE)
_MT5_TRAILING_LOWER_RE = re.compile(r"^([A-Z]{6})([a-z]|[+#!])$")
_MT5_INDEX_BASES = frozenset({
    "US30", "US100", "US500", "US2000", "NAS100", "USTEC", "SPX500", "DJ30",
    "GER30", "GER40", "DE30", "DE40", "UK100", "FRA40", "EU50", "JP225", "HK50",
    "AUS200", "CN50", "WTI", "BRENT", "USOIL", "UKOIL", "XTIUSD", "XBRUSD", "XNGUSD",
})
_FX_6_LETTER_RE = re.compile(r"^[A-Z]{6}$")


def install() -> None:
    """Register this module as ``pynecore.lib.signals`` in the worker process."""
    global _lib, _na_float
    from pynecore import lib
    from pynecore.types.na import NA

    _lib = lib
    _na_float = NA(float)
    mod = sys.modules[__name__]
    lib.signals = mod
    sys.modules["pynecore.lib.signals"] = mod


def _na_value() -> Any:
    if _na_float is not None:
        return _na_float
    return float("nan")


# ── Static detection (Chart backend + preflight) ─────────────────────────


def _source_files(path: Path, root: Path | None) -> list[Path]:
    if root is None:
        return [path] if path.is_file() else []
    return [item for item in sorted(root.rglob("*.py")) if "__pycache__" not in item.parts]


def _collect_signal_imports(tree: ast.AST) -> dict[str, Any]:
    """Inspect imports in an AST module for PyneCore signals/lib/input aliases."""
    explicit_signals_import = False
    star_from_lib = False
    signal_mod_names: set[str] = {"signals"}
    direct_fn_names: set[str] = set()
    lib_aliases: set[str] = {"lib"}
    pynecore_aliases: set[str] = {"pynecore"}
    input_aliases: set[str] = {"input"}
    input_fn_names: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            if node.module == "pynecore.lib.signals":
                explicit_signals_import = True
                for alias in node.names:
                    if alias.name == "*":
                        direct_fn_names.update(("events", "status", "channel_name"))
                    elif alias.name in ("events", "status", "channel_name"):
                        direct_fn_names.add(alias.asname or alias.name)
            elif node.module == "pynecore.lib.input":
                for alias in node.names:
                    if alias.name == "*":
                        input_fn_names.add("signal_channel")
                    elif alias.name == "signal_channel":
                        explicit_signals_import = True
                        input_fn_names.add(alias.asname or alias.name)
            elif node.module == "pynecore.lib":
                for alias in node.names:
                    if alias.name == "*":
                        star_from_lib = True
                    elif alias.name == "signals":
                        explicit_signals_import = True
                        signal_mod_names.add(alias.asname or alias.name)
                    elif alias.name == "input":
                        input_aliases.add(alias.asname or alias.name)
            elif node.module == "pynecore":
                for alias in node.names:
                    if alias.name == "lib":
                        lib_aliases.add(alias.asname or alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "pynecore.lib.signals":
                    explicit_signals_import = True
                    if alias.asname:
                        signal_mod_names.add(alias.asname)
                elif alias.name == "pynecore.lib.input":
                    if alias.asname:
                        input_aliases.add(alias.asname)
                    else:
                        pynecore_aliases.add("pynecore")
                elif alias.name == "pynecore.lib":
                    if alias.asname:
                        lib_aliases.add(alias.asname)
                    else:
                        pynecore_aliases.add("pynecore")
                elif alias.name == "pynecore":
                    pynecore_aliases.add(alias.asname or "pynecore")

    return {
        "explicit_signals_import": explicit_signals_import,
        "star_from_lib": star_from_lib,
        "signal_mod_names": signal_mod_names,
        "direct_fn_names": direct_fn_names,
        "lib_aliases": lib_aliases,
        "pynecore_aliases": pynecore_aliases,
        "input_aliases": input_aliases,
        "input_fn_names": input_fn_names,
    }


def _is_lib_expr(node: ast.AST, lib_aliases: set[str], pynecore_aliases: set[str]) -> bool:
    if isinstance(node, ast.Name) and node.id in lib_aliases:
        return True
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "lib"
        and isinstance(node.value, ast.Name)
        and node.value.id in pynecore_aliases
    )


def _is_signals_module_expr(node: ast.AST, info: dict[str, Any]) -> bool:
    if isinstance(node, ast.Name) and node.id in info["signal_mod_names"]:
        return True
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "signals"
        and _is_lib_expr(node.value, info["lib_aliases"], info["pynecore_aliases"])
    )


def _is_input_module_expr(node: ast.AST, info: dict[str, Any]) -> bool:
    if isinstance(node, ast.Name) and node.id in info["input_aliases"]:
        return True
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "input"
        and _is_lib_expr(node.value, info["lib_aliases"], info["pynecore_aliases"])
    )


def _ast_uses_signals(source: str) -> bool:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return bool(_SIGNALS_RE.search(source))
    info = _collect_signal_imports(tree)
    if info["explicit_signals_import"]:
        return True
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            if node.attr == "signals" and _is_lib_expr(node.value, info["lib_aliases"], info["pynecore_aliases"]):
                return True
            if node.attr == "signal_channel" and _is_input_module_expr(node.value, info):
                return True
            if info["star_from_lib"] and isinstance(node.value, ast.Name) and node.value.id == "signals":
                return True
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            if info["star_from_lib"] and node.id == "signals":
                return True
            if node.id in info["input_fn_names"]:
                return True
    return False


def uses(digest: str, path: Path, root: Path | None) -> bool:
    """Whether the script (or any helper in its project) reads external signals."""
    cached = _uses_cache.get(digest)
    if cached is not None:
        return cached
    found = any(
        _ast_uses_signals(file.read_text(encoding="utf-8", errors="replace"))
        for file in _source_files(path, root)
    )
    _uses_cache[digest] = found
    return found


def _resolve_str_const(expr: ast.AST | None, env: dict[str, str]) -> str | None:
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        ch = expr.value.strip()
        return ch or None
    if isinstance(expr, ast.Name):
        ch = env.get(expr.id, "").strip()
        return ch or None
    return None


def _extract_file_channels(tree: ast.Module) -> tuple[list[str], list[str]]:
    """Extract ``(code_channel_refs, input_default_channel_refs)`` from one AST module."""
    info = _collect_signal_imports(tree)
    direct_fn_names: set[str] = info["direct_fn_names"]
    code_channels: list[str] = []
    code_seen: set[str] = set()
    input_defaults: list[str] = []
    input_seen: set[str] = set()

    def _add_code(ch: str | None) -> None:
        if ch and ch not in code_seen:
            code_seen.add(ch)
            code_channels.append(ch)

    def _add_input_default(ch: str | None) -> None:
        if ch and ch not in input_seen:
            input_seen.add(ch)
            input_defaults.append(ch)

    def _scan_expr(expr: ast.AST | None, env: dict[str, str]) -> None:
        if expr is None:
            return
        for sub in ast.walk(expr):
            if not isinstance(sub, ast.Call):
                continue
            func = sub.func
            is_signals_call = False
            is_input_channel = False
            if isinstance(func, ast.Name):
                if func.id in direct_fn_names:
                    is_signals_call = True
                elif func.id in info["input_fn_names"]:
                    is_input_channel = True
            elif isinstance(func, ast.Attribute):
                if func.attr in ("events", "status", "channel_name") and _is_signals_module_expr(func.value, info):
                    is_signals_call = True
                elif func.attr == "signal_channel" and _is_input_module_expr(func.value, info):
                    is_input_channel = True
            if is_signals_call:
                arg = sub.args[0] if sub.args else next((kw.value for kw in sub.keywords if kw.arg == "channel"), None)
                _add_code(_resolve_str_const(arg, env))
            elif is_input_channel:
                arg = sub.args[0] if sub.args else next((kw.value for kw in sub.keywords if kw.arg == "defval"), None)
                _add_input_default(_resolve_str_const(arg, env))

    def _walk_stmts(stmts: list[ast.stmt], env: dict[str, str]) -> None:
        for stmt in stmts:
            if isinstance(stmt, ast.Assign):
                _scan_expr(stmt.value, env)
                resolved = _resolve_str_const(stmt.value, env)
                for target in stmt.targets:
                    if isinstance(target, ast.Name):
                        if resolved is not None:
                            env[target.id] = resolved
                        else:
                            env.pop(target.id, None)
            elif isinstance(stmt, ast.AnnAssign):
                _scan_expr(stmt.value, env)
                if isinstance(stmt.target, ast.Name):
                    resolved = _resolve_str_const(stmt.value, env) if stmt.value is not None else None
                    if resolved is not None:
                        env[stmt.target.id] = resolved
                    else:
                        env.pop(stmt.target.id, None)
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for dec in stmt.decorator_list:
                    _scan_expr(dec, env)
                for default_expr in stmt.args.defaults:
                    _scan_expr(default_expr, env)
                for kw_default in stmt.args.kw_defaults:
                    _scan_expr(kw_default, env)
                child_env = dict(env)
                for arg in (*stmt.args.posonlyargs, *stmt.args.args, *stmt.args.kwonlyargs):
                    child_env.pop(arg.arg, None)
                if stmt.args.vararg is not None:
                    child_env.pop(stmt.args.vararg.arg, None)
                if stmt.args.kwarg is not None:
                    child_env.pop(stmt.args.kwarg.arg, None)
                _walk_stmts(stmt.body, child_env)
            elif isinstance(stmt, ast.ClassDef):
                for dec in stmt.decorator_list:
                    _scan_expr(dec, env)
                for base in stmt.bases:
                    _scan_expr(base, env)
                _walk_stmts(stmt.body, dict(env))
            elif isinstance(stmt, ast.If):
                _scan_expr(stmt.test, env)
                _walk_stmts(stmt.body, dict(env))
                _walk_stmts(stmt.orelse, dict(env))
            elif isinstance(stmt, (ast.For, ast.AsyncFor)):
                _scan_expr(stmt.iter, env)
                child_env = dict(env)
                if isinstance(stmt.target, ast.Name):
                    child_env.pop(stmt.target.id, None)
                _walk_stmts(stmt.body, child_env)
                _walk_stmts(stmt.orelse, dict(env))
            elif isinstance(stmt, ast.While):
                _scan_expr(stmt.test, env)
                _walk_stmts(stmt.body, dict(env))
                _walk_stmts(stmt.orelse, dict(env))
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                child_env = dict(env)
                for item in stmt.items:
                    _scan_expr(item.context_expr, env)
                    if isinstance(item.optional_vars, ast.Name):
                        child_env.pop(item.optional_vars.id, None)
                _walk_stmts(stmt.body, child_env)
            elif isinstance(stmt, (ast.Try, ast.TryStar)):
                _walk_stmts(stmt.body, dict(env))
                for handler in stmt.handlers:
                    h_env = dict(env)
                    if handler.name:
                        h_env.pop(handler.name, None)
                    _walk_stmts(handler.body, h_env)
                _walk_stmts(stmt.orelse, dict(env))
                _walk_stmts(stmt.finalbody, dict(env))
            elif isinstance(stmt, ast.Match):
                _scan_expr(stmt.subject, env)
                for case in stmt.cases:
                    c_env = dict(env)
                    for pat_node in ast.walk(case.pattern):
                        pat_name = getattr(pat_node, "name", None)
                        if isinstance(pat_name, str):
                            c_env.pop(pat_name, None)
                    _scan_expr(case.guard, c_env)
                    _walk_stmts(case.body, c_env)
            else:
                _scan_expr(stmt, env)

    _walk_stmts(tree.body, {})
    return code_channels, input_defaults


def extract_channel_literals(
    digest: str,
    path: Path,
    root: Path | None,
    *,
    include_input_defaults: bool = True,
) -> tuple[str, ...]:
    """Return literal/constant channel refs passed to ``signals.events/status/channel_name(...)``
    and (when ``include_input_defaults=True``) non-empty ``input.signal_channel(defval=...)`` defaults."""
    cached = _literals_cache.get(digest)
    if cached is None:
        code_channels: list[str] = []
        code_seen: set[str] = set()
        input_defaults: list[str] = []
        input_seen: set[str] = set()
        for file in _source_files(path, root):
            try:
                tree = ast.parse(file.read_text(encoding="utf-8", errors="replace"))
            except SyntaxError:
                continue
            file_code, file_defaults = _extract_file_channels(tree)
            for ch in file_code:
                if ch not in code_seen:
                    code_seen.add(ch)
                    code_channels.append(ch)
            for ch in file_defaults:
                if ch not in input_seen:
                    input_seen.add(ch)
                    input_defaults.append(ch)
        cached = (tuple(code_channels), tuple(input_defaults))
        _literals_cache[digest] = cached
    code_tuple, default_tuple = cached
    if not include_input_defaults:
        return code_tuple
    if not default_tuple:
        return code_tuple
    merged = list(code_tuple)
    seen = set(code_tuple)
    for ch in default_tuple:
        if ch not in seen:
            seen.add(ch)
            merged.append(ch)
    return tuple(merged)


# ── Record normalization & B4 bar attribution ────────────────────────────


def normalize_record(record: dict[str, Any]) -> dict[str, Any]:
    """Convert a platform ``SignalRecord`` (or already-normalized event) into the script-facing dict."""
    if "signalId" in record or "eventTime" in record:
        return {
            "id": str(record.get("signalId") or record.get("id") or ""),
            "seq": int(record.get("seq") or 0),
            "time": int(record.get("eventTime") if record.get("eventTime") is not None else record.get("time") or 0),
            "receivedAt": int(record.get("receivedAt") or 0),
            "channelId": str(record.get("channelId") or ""),
            "channelName": str(record.get("channelName") or ""),
            "contentType": str(record.get("contentType") or "json"),
            "payload": record.get("payload"),
        }
    return {
        "id": str(record.get("id") or ""),
        "seq": int(record.get("seq") or 0),
        "time": int(record.get("time") or 0),
        "receivedAt": int(record.get("receivedAt") or 0),
        "channelId": str(record.get("channelId") or ""),
        "channelName": str(record.get("channelName") or ""),
        "contentType": str(record.get("contentType") or "json"),
        "payload": record.get("payload"),
    }


def attribute_events(
    bar_opens: list[int],
    raw_events: list[dict[str, Any]],
) -> dict[int, list[dict[str, Any]]]:
    """Attribute events to bar open timestamps per B4 rules:

    - Normal ``[bar_open, bar_close)`` attaches to that bar.
    - Gap between bars (``prev_close <= event_time < next_open``) or after the last closed bar
      with no covering forming bar attaches to the immediately preceding bar.
    - If inside a forming bar (which is included at the end of ``bar_opens``), attaches to it.
    - Events earlier than the first bar in the window are excluded.
    - Original ``time`` on every event is preserved unmodified.
    """
    if not bar_opens or not raw_events:
        return {}
    first_open = bar_opens[0]
    by_bar: dict[int, list[dict[str, Any]]] = {}
    for item in raw_events:
        ev = normalize_record(item)
        ev_time = ev["time"]
        if ev_time < first_open:
            continue
        idx = bisect.bisect_right(bar_opens, ev_time) - 1
        if idx < 0:
            continue
        bar_time = bar_opens[idx]
        by_bar.setdefault(bar_time, []).append(ev)
    for bucket in by_bar.values():
        bucket.sort(key=lambda item: (item["time"], item["seq"]))
    return by_bar


class SignalContext:
    """Thread-local runtime store holding attributed external signals and statuses for one script run."""

    def __init__(self, data: dict[str, Any] | None = None, bar_opens: list[int] | None = None):
        self._lock = threading.Lock()
        self._bar_opens: list[int] = list(bar_opens or [])
        self._raw_events: dict[str, dict[int, dict[str, Any]]] = {}
        self._by_channel: dict[str, dict[int, list[dict[str, Any]]]] = {}
        self._statuses: dict[str, str] = {}
        self._channel_names: dict[str, str] = {}
        self._aliases: dict[str, str] = {}
        self._lower_keys: dict[str, str] = {}
        self._last_closed_bar_time: int | None = None
        self._last_closed_max_event_time: int | None = None
        if data:
            self.update(data)

    def _rebuild_lookups_locked(self) -> None:
        lower: dict[str, str] = {}
        for key in (*self._statuses.keys(), *self._channel_names.keys(), *self._raw_events.keys()):
            k = key.strip()
            if k:
                lower.setdefault(k.casefold(), k)
        for alias, canonical in self._aliases.items():
            a = alias.strip()
            if a and canonical:
                lower[a.casefold()] = canonical
        self._lower_keys = lower

    def _resolve_key_locked(self, channel: str) -> str:
        if channel in self._by_channel or channel in self._statuses or channel in self._channel_names:
            return channel
        if channel in self._aliases:
            return self._aliases[channel]
        lowered = channel.casefold()
        if lowered in self._lower_keys:
            return self._lower_keys[lowered]
        return channel

    def update(self, data: dict[str, Any] | None) -> None:
        if not data:
            return
        raw_events = data.get("events") or {}
        statuses = data.get("status") or {}
        names = data.get("channelNames") or {}
        aliases = data.get("aliases") or {}
        with self._lock:
            next_raw: dict[str, dict[int, dict[str, Any]]] = {}
            for ch, items in raw_events.items():
                if not isinstance(items, list):
                    continue
                by_seq: dict[int, dict[str, Any]] = {}
                for item in items:
                    ev = normalize_record(item)
                    by_seq[ev["seq"]] = ev
                next_raw[str(ch)] = by_seq
            self._raw_events = next_raw
            self._statuses = {str(ch): str(st) for ch, st in statuses.items()}
            self._channel_names = {str(ch): str(name) for ch, name in names.items()}
            self._aliases = {str(k): str(v) for k, v in aliases.items() if k and v}
            self._rebuild_lookups_locked()
            self._rebuild_locked()

    def merge_delta(self, data: dict[str, Any] | None) -> None:
        """Incrementally merge newly arrived events and metadata without rebuilding the entire window."""
        if not data:
            return
        raw_events = data.get("events") or {}
        statuses = data.get("status")
        names = data.get("channelNames")
        aliases = data.get("aliases")
        with self._lock:
            if isinstance(statuses, dict):
                for ch, st in statuses.items():
                    self._statuses[str(ch)] = str(st)
            if isinstance(names, dict):
                for ch, name in names.items():
                    self._channel_names[str(ch)] = str(name)
            if isinstance(aliases, dict):
                for k, v in aliases.items():
                    if k and v:
                        self._aliases[str(k)] = str(v)
            first_open = self._bar_opens[0] if self._bar_opens else None
            for ch_raw, items in raw_events.items():
                if not isinstance(items, list):
                    continue
                ch = str(ch_raw)
                seq_map = self._raw_events.setdefault(ch, {})
                ch_buckets = self._by_channel.setdefault(ch, {})
                touched_bars: set[int] = set()
                for item in items:
                    ev = normalize_record(item)
                    seq = ev["seq"]
                    prev = seq_map.get(seq)
                    seq_map[seq] = ev
                    if first_open is None or ev["time"] < first_open:
                        continue
                    idx = bisect.bisect_right(self._bar_opens, ev["time"]) - 1
                    if idx < 0:
                        continue
                    bar_time = self._bar_opens[idx]
                    bucket = ch_buckets.setdefault(bar_time, [])
                    if prev is not None:
                        bucket[:] = [existing for existing in bucket if existing["seq"] != seq]
                    bucket.append(ev)
                    touched_bars.add(bar_time)
                for bar_time in touched_bars:
                    ch_buckets[bar_time].sort(key=lambda entry: (entry["time"], entry["seq"]))
            self._rebuild_lookups_locked()

    def set_bar_opens(self, bar_opens: list[int]) -> None:
        with self._lock:
            self._bar_opens = list(bar_opens)
            self._rebuild_locked()

    def mark_closed(self, bar_time: int) -> None:
        """Record the max signal event timestamp actually observed on ``bar_time`` when it closed."""
        with self._lock:
            max_ev_time: int | None = None
            for ch_buckets in self._by_channel.values():
                bucket = ch_buckets.get(bar_time)
                if bucket:
                    cand = bucket[-1]["time"]
                    if max_ev_time is None or cand > max_ev_time:
                        max_ev_time = cand
            self._last_closed_bar_time = bar_time
            self._last_closed_max_event_time = max_ev_time

    def append_bar(self, bar_time: int) -> bool:
        """Append a newly opened bar timestamp and move any ``ev["time"] >= bar_time`` events
        from the previous tail bucket onto ``bar_time`` in O(tail bucket size).

        Returns ``True`` when the previously committed closed bar had actually executed with a
        signal whose timestamp belongs to ``bar_time`` (requiring a clean recompute so live matches
        history and ``var`` state is uncorrupted). Off-hours/weekend signals have ``time < bar_time``
        so they never trigger a false recompute.
        """
        with self._lock:
            if not self._bar_opens:
                self._bar_opens.append(bar_time)
                self._rebuild_locked()
                return False
            prev_bar = self._bar_opens[-1]
            if bar_time <= prev_bar:
                return False
            self._bar_opens.append(bar_time)
            for ch_buckets in self._by_channel.values():
                prev_bucket = ch_buckets.get(prev_bar)
                if not prev_bucket:
                    continue
                stay: list[dict[str, Any]] = []
                moved: list[dict[str, Any]] = []
                for ev in prev_bucket:
                    if ev["time"] >= bar_time:
                        moved.append(ev)
                    else:
                        stay.append(ev)
                if moved:
                    if stay:
                        ch_buckets[prev_bar] = stay
                    else:
                        del ch_buckets[prev_bar]
                    target_bucket = ch_buckets.setdefault(bar_time, [])
                    target_bucket.extend(moved)
                    target_bucket.sort(key=lambda entry: (entry["time"], entry["seq"]))
            return (
                self._last_closed_bar_time == prev_bar
                and self._last_closed_max_event_time is not None
                and self._last_closed_max_event_time >= bar_time
            )

    def _rebuild_locked(self) -> None:
        self._by_channel = {
            ch: attribute_events(self._bar_opens, list(by_seq.values()))
            for ch, by_seq in self._raw_events.items()
        }

    def events_at(self, channel: str, bar_time: int) -> list[dict[str, Any]]:
        if not channel:
            return []
        with self._lock:
            key = self._resolve_key_locked(channel)
            bucket = self._by_channel.get(key, {}).get(bar_time)
            if not bucket:
                return []
            live_name = self._channel_names.get(key, "")
            if live_name:
                return [{**item, "channelName": live_name} for item in bucket]
            return [dict(item) for item in bucket]

    def status_of(self, channel: str) -> str:
        if not channel:
            return "empty"
        with self._lock:
            key = self._resolve_key_locked(channel)
            st = self._statuses.get(key)
            if st in _VALID_STATUSES:
                return st
            return "empty"

    def channel_name_of(self, channel: str) -> str:
        if not channel:
            return ""
        with self._lock:
            key = self._resolve_key_locked(channel)
            return self._channel_names.get(key, "")


def use(ctx: SignalContext | None) -> None:
    """Bind the current worker instance thread to ``ctx`` (or clear with None)."""
    _local.ctx = ctx


# ── Public Pine-script API (pynecore.lib.signals) ────────────────────────


def events(channel: str) -> list[dict[str, Any]]:
    """Return external signal events attributed to the current chart bar for ``channel``."""
    ch = str(channel).strip() if channel is not None else ""
    if not ch:
        return []
    ctx: SignalContext | None = getattr(_local, "ctx", None)
    if ctx is None or _lib is None:
        return []
    bar_time = getattr(_lib, "_time", None)
    if bar_time is None:
        bar_time = getattr(_lib, "time", None)
    if bar_time is None:
        return []
    try:
        ts = int(bar_time)
    except (TypeError, ValueError):
        return []
    return ctx.events_at(ch, ts)


def status(channel: str) -> str:
    """Return channel health: ``"ok" | "disabled" | "deleted" | "not_found" | "reconnecting" | "error" | "empty"``."""
    ch = str(channel).strip() if channel is not None else ""
    if not ch:
        return "empty"
    ctx: SignalContext | None = getattr(_local, "ctx", None)
    if ctx is None:
        return "empty"
    return ctx.status_of(ch)


def channel_name(channel: str) -> str:
    """Return the human-readable channel name for ``channel``, or empty string if unknown."""
    ch = str(channel).strip() if channel is not None else ""
    if not ch:
        return ""
    ctx: SignalContext | None = getattr(_local, "ctx", None)
    if ctx is None:
        return ""
    return ctx.channel_name_of(ch)


def field(event: Any, *keys: str, default: Any = "") -> Any:
    """Read the first non-empty key from ``event["payload"]`` (when payload is a dict).

    Safe to call from ``@pyne`` scripts without triggering PyneCore's ``or`` -> ``bool``
    or ``== None`` float-tolerance traps.
    """
    if not isinstance(event, dict):
        return default
    payload = event.get("payload")
    if not isinstance(payload, dict):
        return default
    for key in keys:
        if key in payload:
            val = payload[key]
            if val is None:
                continue
            if isinstance(val, str):
                stripped = val.strip()
                if stripped:
                    return stripped
                continue
            return val
    return default


def num(event: Any, *keys: str) -> Any:
    """Read a numeric value from ``event["payload"]`` by candidate keys, returning ``na(float)`` if invalid."""
    raw = field(event, *keys, default=None)
    if raw is None or isinstance(raw, bool):
        return _na_value()
    if isinstance(raw, (int, float)):
        fval = float(raw)
        return fval if math.isfinite(fval) else _na_value()
    if isinstance(raw, str):
        cleaned = raw.strip().replace(",", "")
        if not cleaned:
            return _na_value()
        try:
            fval = float(cleaned)
        except ValueError:
            return _na_value()
        return fval if math.isfinite(fval) else _na_value()
    return _na_value()


@dataclass(frozen=True, slots=True)
class _ParsedSymbol:
    raw_prefix: str
    market: str
    core: str
    loose_core: str
    equity_suffix: str
    suffix_conflict: bool
    kind: str  # "spot" | "perp" | "delivery"
    delivery_tag: str


def _is_delivery_date(token: str) -> bool:
    if len(token) == 6 and token.isdigit():
        yy, mm, dd = int(token[:2]), int(token[2:4]), int(token[4:6])
        return 20 <= yy <= 99 and 1 <= mm <= 12 and 1 <= dd <= 31
    if len(token) == 8 and token.isdigit():
        yyyy, mm, dd = int(token[:4]), int(token[4:6]), int(token[6:8])
        return 2020 <= yyyy <= 2099 and 1 <= mm <= 12 and 1 <= dd <= 31
    return bool(re.fullmatch(r"\d{1,2}(?:JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)\d{2}", token))


def _canonical_delivery_tag(token: str) -> str:
    if len(token) == 8 and token.isdigit():
        return token[2:]
    return token


def _strip_mt5_broker_suffix(raw_body: str, is_mt5_prefix: bool) -> str:
    """Strip common MT5 broker suffixes in loose mode without touching stock share classes (e.g. BRK.B)."""
    text = raw_body.strip()
    if not text:
        return text
    # 1. Unambiguous multi-letter dot suffixes (.pro, .raw, .ecn, .cash, .micro, ...)
    multi = _MT5_MULTI_DOT_SUFFIX_RE.search(text)
    if multi and multi.start() > 0:
        return text[:multi.start()]
    # 2. Single-letter dot suffix (.a, .m, .c, .i, .e, .r, ...) ONLY on 6-letter FX/metal, index, or MT5 prefix
    single_dot = _MT5_SINGLE_DOT_SUFFIX_RE.match(text)
    if single_dot:
        base_up = single_dot.group(1).upper()
        if is_mt5_prefix or _FX_6_LETTER_RE.fullmatch(base_up) or base_up in _MT5_INDEX_BASES:
            return single_dot.group(1)
    # 3. Trailing word suffix on 6-letter FX/metal (e.g. XAUUSDmicro, EURUSDpro)
    word = _MT5_TRAILING_WORD_RE.match(text)
    if word:
        return word.group(1)
    # 4. Trailing lowercase letter or broker symbol (+, #, !) after 6-letter uppercase FX/metal (e.g. XAUUSDm, EURUSD+)
    lower = _MT5_TRAILING_LOWER_RE.match(text)
    if lower:
        return lower.group(1)
    # 5. Under an explicit MT5 prefix, also strip a single trailing uppercase broker letter after a 6-letter FX/metal
    if is_mt5_prefix and len(text) == 7 and text[:6].isalpha() and text[6] in "MmCcIiEeRrSsXxZzAaBbPp+#!":
        return text[:6]
    return text


def _normalize_xbt(core: str) -> str:
    if core.startswith("XBT"):
        rest = core[3:]
        if not rest or rest in _XBT_QUOTES:
            return "BTC" + rest
    return core


def _parse_symbol(raw: str, *, explicit_prefix: str | None = None) -> _ParsedSymbol:
    """Parse ``raw`` into canonical market/prefix, core code, exchange suffix, and contract kind."""
    orig = raw.strip()
    if not orig:
        return _ParsedSymbol("", "", "", "", "", False, "spot", "")
    prefix_raw = ""
    body_orig = orig
    if explicit_prefix is not None and explicit_prefix.strip():
        prefix_raw = explicit_prefix.strip().upper()
        # PyneCore sets syminfo.ticker = f"{prefix}:{ticker}" while also setting syminfo.prefix = prefix.
        if body_orig.upper().startswith(prefix_raw + ":"):
            body_orig = body_orig[len(prefix_raw) + 1:].strip()
    elif ":" in orig:
        parts = orig.split(":")
        if len(parts) >= 3:
            if "/" in parts[1]:
                # CCXT contract with exchange prefix, e.g. BINANCE:BTC/USDT:USDT or BINANCE:BTC/USDT:USDT-260626
                prefix_raw = parts[0].strip().upper()
                body_orig = ":".join(parts[1:]).strip()
            else:
                # 3-part broker gateway symbol, e.g. MT5:ICMARKETS:EURUSD (matches pine/symbols.py:split_symbol)
                prefix_raw = f"{parts[0].strip().upper()}:{parts[1].strip().upper()}"
                body_orig = ":".join(parts[2:]).strip()
        else:
            left, right = parts[0].strip(), parts[1].strip()
            if "/" in left:
                # Bare CCXT contract like BTC/USDT:USDT or BTC/USDT:USDT-260626 (no exchange prefix)
                body_orig = orig
            else:
                prefix_raw = left.upper()
                body_orig = right

    market, prefix_suffix = _PREFIX_MARKET_SUFFIX.get(prefix_raw, (prefix_raw, ""))
    is_mt5_prefix = prefix_raw.startswith("MT5:")
    body_up = body_orig.upper()
    kind = "spot"
    delivery_tag = ""

    # 1. CCXT settle suffix `:USDT` / `:USD` / `:BTC` / `:USDT-260626`
    if ":" in body_up:
        base_part, settle_part = body_up.split(":", 1)
        body_up = base_part.strip()
        body_orig = body_orig.split(":", 1)[0].strip()
        settle_up = settle_part.strip()
        deliv = _DELIVERY_SEP_DATE_RE.search(settle_up)
        if deliv and _is_delivery_date(deliv.group(1)):
            kind = "delivery"
            delivery_tag = _canonical_delivery_tag(deliv.group(1))
        else:
            kind = "perp"

    # 2. Explicit delivery suffix on body (`BTCUSDT-260626`, `BTCUSDT_260626`, `BTC-26JUN26`, `BTCUSDT260626`)
    if kind == "spot":
        deliv = _DELIVERY_SEP_DATE_RE.search(body_up)
        if deliv and deliv.start() > 0 and _is_delivery_date(deliv.group(1)):
            body_up = body_up[:deliv.start()]
            body_orig = body_orig[:deliv.start()]
            kind = "delivery"
            delivery_tag = _canonical_delivery_tag(deliv.group(1))
        else:
            bare_deliv = _DELIVERY_BARE_DATE_RE.fullmatch(body_up)
            if bare_deliv and _is_delivery_date(bare_deliv.group(2)):
                body_up = bare_deliv.group(1)
                body_orig = body_orig[:len(body_up)]
                kind = "delivery"
                delivery_tag = _canonical_delivery_tag(bare_deliv.group(2))

    # 3. Perpetual suffixes (.P, -PERP, _PERP, -SWAP, _SWAP, PERP, KuCoin USDTM)
    if kind == "spot":
        for suffix in _PERP_SUFFIXES:
            if body_up.endswith(suffix) and len(body_up) > len(suffix):
                body_up = body_up[:-len(suffix)]
                body_orig = body_orig[:-len(suffix)]
                kind = "perp"
                break
        else:
            if body_up.endswith("USDTM") and len(body_up) > 5:
                body_up = body_up[:-1]
                body_orig = body_orig[:-1]
                kind = "perp"

    # 4. Yahoo FX `=X` normalization (aligned with modules/market/backend/codes.py:fx_canonical)
    #    USDJPY <-> FX:JPY=X, USDCNY <-> FX:CNY=X, EURUSD <-> FX:EURUSD=X
    is_yahoo_fx = False
    if kind == "spot" and body_up.endswith("=X") and len(body_up) > 2:
        is_yahoo_fx = True
        fx_base = body_up[:-2].replace("/", "").replace("-", "").replace("_", "").strip()
        if len(fx_base) == 3 and fx_base.isalpha() and fx_base != "USD":
            fx_base = "USD" + fx_base
        body_up = fx_base
        body_orig = fx_base

    # 5. Equity exchange suffix (.SH/.SZ/.BJ/.HK/.TW/.TWO/.SS/.US/...), skipped for US share classes like BRK.B
    ticker_suffix = ""
    if kind == "spot" and not is_yahoo_fx:
        match = _EQUITY_EXCHANGE_SUFFIX_RE.search(body_up)
        if match and match.start() > 0:
            raw_sfx = match.group(1).upper()
            raw_sfx = _EQUITY_SUFFIX_ALIASES.get(raw_sfx, raw_sfx)
            if market != "US" or raw_sfx == "US":
                ticker_suffix = raw_sfx
                body_up = body_up[:match.start()]
                body_orig = body_orig[:match.start()]

    suffix_conflict = bool(prefix_suffix and ticker_suffix and prefix_suffix != ticker_suffix)
    effective_suffix = ticker_suffix or prefix_suffix

    # 6. Build exact core (normalizing separators and share-class `.` / `-`, e.g. BRK-B <-> BRK.B)
    #    and loose core (additionally stripping MT5 broker suffixes like XAUUSDm, EURUSD.a, EURUSD.pro, US100.cash).
    def _clean_core(text: str) -> str:
        c = text.upper().replace("/", "").replace("-", "").replace("_", "").replace(".", "").strip()
        if (market == "HK" or effective_suffix == "HK") and c.isdigit() and 1 <= len(c) <= 5:
            c = c.zfill(5)
        return _normalize_xbt(c)

    core = _clean_core(body_up)
    if kind == "spot" and not ticker_suffix and not is_yahoo_fx and market not in ("US", "CN", "HK", "TW"):
        stripped = _strip_mt5_broker_suffix(body_orig, is_mt5_prefix)
        loose_core = _clean_core(stripped)
    else:
        loose_core = core

    return _ParsedSymbol(
        raw_prefix=prefix_raw,
        market=market,
        core=core,
        loose_core=loose_core,
        equity_suffix=effective_suffix,
        suffix_conflict=suffix_conflict,
        kind=kind,
        delivery_tag=delivery_tag,
    )


def _cores_equal(r: _ParsedSymbol, c: _ParsedSymbol, *, loose: bool) -> bool:
    if r.suffix_conflict or c.suffix_conflict:
        return False
    if r.equity_suffix and c.equity_suffix and r.equity_suffix != c.equity_suffix:
        return False
    r_val = r.loose_core if loose else r.core
    c_val = c.loose_core if loose else c.core
    if not r_val or not c_val:
        return False
    if r_val == c_val:
        return True
    # Bare HK numeric codes (e.g. "700" vs HK:00700.HK) normalize to 5 digits when either side is HK.
    is_hk = (r.market == "HK" or r.equity_suffix == "HK" or c.market == "HK" or c.equity_suffix == "HK")
    if is_hk and r_val.isdigit() and c_val.isdigit() and len(r_val) <= 5 and len(c_val) <= 5:
        return r_val.zfill(5) == c_val.zfill(5)
    return False


def _prefixes_match(r: _ParsedSymbol, c: _ParsedSymbol, *, loose: bool) -> bool:
    if r.market == c.market:
        return True
    if loose and r.raw_prefix in _FX_LOOSE_PREFIXES and c.raw_prefix in _FX_LOOSE_PREFIXES:
        return True
    return False


def matches_symbol(
    raw_symbol: Any,
    loose: bool = True,
    *,
    chart_prefix: str | None = None,
    chart_ticker: str | None = None,
) -> bool:
    """Match an incoming signal's symbol against the current chart's ``syminfo``.

    - Market prefix synonyms (``NASDAQ``/``NYSE``->``US``, ``SSE``->``CN``+``.SH``, ``HKEX``->``HK``,
      ``TWSE``->``TW``+``.TW``, ``TPEX``->``TW``+``.TWO``) align TradingView/broker symbols to TALYX ``syminfo``
      while inferring exchange suffixes to prevent cross-exchange collisions (``SSE:000001`` != ``CN:000001.SZ``).
    - FX broker prefixes (``OANDA``/``FXCM``/``FOREXCOM``/``IDC``/``TVC``) map to ``FX`` in ``loose=True`` mode
      and require exact prefix match in ``loose=False`` mode.
    - Separates crypto ``spot`` / ``perp`` / ``delivery`` contracts and preserves numeric multipliers
      (``1000PEPEUSDT`` never matches ``PEPEUSDT``).
    - Bare codes without exchange prefix match loosely when ``loose=True`` and are skipped when ``loose=False``.
    """
    if raw_symbol is None:
        return False
    text = str(raw_symbol).strip()
    if not text:
        return False

    if chart_prefix is None or chart_ticker is None:
        if _lib is None:
            return False
        sym = getattr(_lib, "syminfo", None)
        if sym is None:
            return False
        if chart_prefix is None:
            chart_prefix = str(getattr(sym, "prefix", "") or "")
        if chart_ticker is None:
            chart_ticker = str(getattr(sym, "ticker", "") or "")

    c = _parse_symbol(chart_ticker, explicit_prefix=chart_prefix)
    if not c.core:
        return False

    r = _parse_symbol(text)
    if not r.core:
        return False

    if r.raw_prefix:
        if not _prefixes_match(r, c, loose=loose):
            return False
        if r.kind != c.kind:
            return False
        if r.kind == "delivery" and r.delivery_tag != c.delivery_tag:
            return False
        return _cores_equal(r, c, loose=loose)

    # Bare code without exchange prefix
    if not loose:
        return False
    if r.kind == "delivery" or c.kind == "delivery":
        if r.kind != "delivery" or c.kind != "delivery" or r.delivery_tag != c.delivery_tag:
            return False
    elif r.kind == "perp" and c.kind != "perp":
        return False
    return _cores_equal(r, c, loose=True)
