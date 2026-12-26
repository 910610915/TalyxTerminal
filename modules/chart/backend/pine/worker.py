"""Pine worker process: long-lived stepped PyneCore runners, one per indicator instance.

Run as ``python -m modules.chart.backend.pine.worker FEEDS [site dir ...]`` (FEEDS: where this
worker writes other symbols' and timeframes' bars for ``request.security``, see ``feed.py``; extra
site dirs of a project's own dependency environment come first on ``sys.path``; compiled code goes to
``PYTHONPYCACHEPREFIX``). JSON lines on stdin and stdout; see ``process.py`` for the protocol.
Each instance runs in its own thread on the patched PyneCore (``runner_context``): its code runs
in its own run state and the engine lock serializes instances. Rows go out as one replace after
warmup, then one append per closed bar and one update per forming tick, in order per instance.

Other symbols and timeframes (``request.security``, ``request.security_lower_tf``) are asked
for when PyneCore resolves the context, whether its symbol and timeframe are constants or come
from inputs: it asks the TALYX feed for the symbol's info first (``TalyxFeed``), and the
instance's thread waits there until Chart has written the bars (``Instance.need``). A lower
timeframe of raw price fields is read here instead of in a child (``intrabars.py``).

A script that reads the chart's visible range gets its chart's in its params (``visible.py``);
``last_bar_index`` and ``last_bar_time`` on historical bars are the dataset's last bar, as in Pine.
"""
from __future__ import annotations

import importlib
import math
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import traceback
from collections import deque
from contextlib import contextmanager
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path

import orjson

os.environ["PYNE_SAVE_SCRIPT_TOML"] = "0"

from pynecore import lib  # noqa: E402
from pynecore.core import runner_context, script, viz  # noqa: E402
from pynecore.core import security as pyne_security  # noqa: E402
from pynecore.core.script_runner import LIVE_TRANSITION, ScriptRunner, import_script  # noqa: E402
from pynecore.core.syminfo import SymInfo  # noqa: E402
from pynecore.types.color import Color  # noqa: E402
from pynecore.types.na import NA  # noqa: E402
from pynecore.types.ohlcv import OHLCV  # noqa: E402
from talyx_sdk.atomic import write_text_atomic  # noqa: E402

from modules.chart.backend.pine import intrabars, visible  # noqa: E402
from modules.chart.backend.pine import signals as pine_signals  # noqa: E402
from modules.chart.backend.pine.feed import (  # noqa: E402
    TalyxFeed,
    TalyxFeedConfig,
    cleanup_child_crashes,
    feed_file,
    forming_file,
    install_security_child_hook,
    read_child_crash,
    row_line,
)
from modules.chart.backend.pine.symbols import (  # noqa: E402
    color_param,
    is_transient_io_error,
    sec_key,
)

intrabars.quiet_empty_periods()  # at import, not in main(): the security children import this module too


def install_inputs() -> None:
    """Adapt PyneCore's inputs to Chart's JSON params: accept flexible colour formats (``#F00``, ``color.red``, CSS),
    mark ``input.time`` as ``"time"``, and coerce ``Color`` / ``Enum`` overrides on bare ``input(...)`` too."""
    call_input = script._Input.__call__
    color_input, time_input = script._Input.color.__func__, script._Input.time.__func__

    def call_(self, defval, *args, _id: str = "", **kwargs):
        if isinstance(defval, Color) and _id in script._old_input_values:
            raw = script._old_input_values[_id]
            if not isinstance(raw, Color):
                script._old_input_values[_id] = Color(color_param(raw))
        elif isinstance(defval, Enum) and _id in script._old_input_values:
            raw = script._old_input_values[_id]
            if not isinstance(raw, type(defval)):
                script._old_input_values[_id] = type(defval)(raw)
        value = call_input(self, defval, *args, _id=_id, **kwargs)
        if isinstance(defval, Enum) and _id in script.inputs:
            script.inputs[_id].input_type = "enum"
        return value

    def color(cls, defval, *args, _id: str = "", **kwargs):
        if _id in script._old_input_values:
            script._old_input_values[_id] = color_param(script._old_input_values[_id])
        return color_input(cls, defval, *args, _id=_id, **kwargs)

    def time_(cls, defval, *args, _id: str = "", **kwargs):
        value = time_input(cls, defval, *args, _id=_id, **kwargs)
        script.inputs[_id].input_type = "time"
        return value

    def signal_channel(cls, defval: str = "", title: str | None = None,
                       tooltip: str | None = None, inline: str | None = None,
                       group: str | None = None, confirm: bool | None = False,
                       display=None, active: bool | None = None, *, _id: str = "", **__) -> str:
        raw_default = "" if defval is None else str(defval)
        if _id in script._old_input_values:
            raw_override = script._old_input_values[_id]
            script._old_input_values[_id] = "" if raw_override is None else str(raw_override)
        value = cls.string(raw_default, title, tooltip=tooltip, inline=inline, group=group,
                           confirm=confirm, display=display, _id=_id)
        script.inputs[_id].input_type = "signal_channel"
        return value

    script._Input.__call__ = call_
    script._Input.color = classmethod(color)
    script._Input.time = classmethod(time_)
    script._Input.signal_channel = classmethod(signal_channel)


def install_pynecore_fixes() -> None:
    """Fix PyneCore 6.10.7 runtime defects that otherwise break valid Pine scripts in TALYX."""
    # 1. PyneCore 6.10.7 defines polyline.style_* as empty LineEnum("") instead of line.style_* codes.
    for attr in ("style_solid", "style_dashed", "style_dotted", "style_arrow_left", "style_arrow_right", "style_arrow_both"):
        if hasattr(lib.line, attr) and hasattr(lib.polyline, attr):
            setattr(lib.polyline, attr, getattr(lib.line, attr))
    defaults = getattr(lib.polyline.new, "__defaults__", None)
    if isinstance(defaults, tuple) and len(defaults) >= 7 and defaults[5] == "":
        patched = list(defaults)
        patched[5] = lib.line.style_solid
        lib.polyline.new.__defaults__ = tuple(patched)
    # 2. Isolate pynecore.types.na._bool_na per runner context so na_bool=True scripts never leak.
    if "pynecore.types.na" not in runner_context._EXTRA_KEYS:
        runner_context._EXTRA_KEYS["pynecore.types.na"] = ("_bool_na",)
    # 3. Track each Instance's security child states so Instance.stop() signals stop_event immediately.
    orig_setup = getattr(pyne_security, "setup_security_states", None)
    if orig_setup is not None and not getattr(orig_setup, "_talyx_wrapped", False):
        def tracked_setup_security_states(*args, **kwargs):
            result = orig_setup(*args, **kwargs)
            sec_states = result[0] if isinstance(result, tuple) and result else None
            thread = threading.current_thread()
            if isinstance(sec_states, dict) and isinstance(thread, Instance):
                thread.register_sec_states(sec_states)
            return result

        tracked_setup_security_states._talyx_wrapped = True
        pyne_security.setup_security_states = tracked_setup_security_states
    # 4. Abort security child waits immediately once Instance.stop() is requested, preventing
    #    chart threads from deadlocking on done_event/data_ready after stop_event ends the child cleanly.
    orig_wait = getattr(pyne_security, "_wait_with_liveness", None)
    if orig_wait is not None and not getattr(orig_wait, "_talyx_wrapped", False):
        def tracked_wait_with_liveness(event, sec_id, sec_processes, failed_children=None):
            thread = threading.current_thread()
            if isinstance(thread, Instance) and thread.stopped:
                raise MissingData("stopped")
            orig_wait(event, sec_id, sec_processes, failed_children)
            if isinstance(thread, Instance) and thread.stopped:
                raise MissingData("stopped")

        tracked_wait_with_liveness._talyx_wrapped = True
        pyne_security._wait_with_liveness = tracked_wait_with_liveness
    # 5. Record per-child tracebacks in isolated crash files so errors never scrape shared stderr logs.
    install_security_child_hook()


install_inputs()  # at import too: the security children run the script's inputs as well
install_pynecore_fixes()
pine_signals.install()

_out = threading.Lock()
_imports = threading.Lock()
_owner_lock = threading.Lock()
_active_owner: tuple[str, int, int] | None = None
_describe_wait_lock = threading.Lock()
_describe_waiting = 0
_forming_lock = threading.Lock()
_forming_io_locks: dict[str, threading.Lock] = {}
# key -> (path, row_or_none, dirty, monotonic_version)
_forming_feeds: dict[str, tuple[Path, list | None, bool, int]] = {}
_STOP = object()
_DRAWING_MODULES = (lib.line, lib.label, lib.box, lib.table, lib.polyline, lib.linefill)
MAX_BARS = 50_000
RETIRE_DELAY_SECONDS = 60.0
_SEC_CRASH_RE = re.compile(r"Security process for '([^']+)' died unexpectedly")

_sec_key = sec_key
_protocol = sys.stdout
FEEDS: Path = Path()
READY: set[str] = set()  # feeds whose history is written
FEED_GEN: dict[str, int] = {}  # key -> active immutable generation written on disk
RETIRED_FILES: deque[tuple[float, str, int, Path]] = deque()
FAILED: dict[str, str] = {}  # feeds Chart could not supply, and why
_feeds = threading.Condition()  # READY and FAILED change under it
MAX_CONTEXTS = 40  # (symbol, timeframe) pairs one script may request: TradingView's limit
SLICE_SECONDS = 0.05  # history runs this long between turns of the other instances
LIVE: set[Instance] = set()  # instances past their history (their real-time bars come first)
NEED_SECONDS = float(os.environ.get("TALYX_PINE_NEED_SECONDS", "60"))  # tests shorten it


class MissingData(Exception):
    """A feed a script requests cannot be had; the message says which and why. ``series`` ([symbol, timeframe, reason,
    number]) is for Chart to say it in the user's words: "too_many" pairs past the limit (number), "no_bars" within
    the time (number of seconds); a reason Chart gave (``feed_failed``) is in its words already."""

    def __init__(self, message: str, series: list | None = None):
        super().__init__(message)
        self.series = series


@contextmanager
def unlocked():
    """The engine lock let go entirely while this thread waits (other instances keep stepping),
    then taken back level by level with the same runner contexts."""
    entered = list(runner_context._stack[1:]) + [runner_context._current] if runner_context._lock._is_owned() else []
    for _ in entered:
        runner_context.release()
    try:
        yield
    finally:
        for context in entered:
            runner_context.acquire(context)


def _dumps_bytes(value) -> bytes:
    return orjson.dumps(value, option=orjson.OPT_NON_STR_KEYS)


def _dumps_text(value) -> str:
    return orjson.dumps(value, option=orjson.OPT_NON_STR_KEYS).decode("utf-8")


def emit(message: dict, instance: Instance | None = None) -> None:
    """An instance that was stopped says nothing more: a restarted instance keeps its id, and
    its earlier run must not land after the new run's replace (the Host also drops what an earlier
    run of the id wrote before it stopped, by ``run``)."""
    if instance is not None:
        message = {**message, "run": instance.generation}
    payload = _dumps_bytes(message) + b"\n"
    with _out:
        if instance is not None and instance.stopped:
            return
        if hasattr(_protocol, "buffer"):
            _protocol.buffer.write(payload)
            _protocol.buffer.flush()
        elif "b" in getattr(_protocol, "mode", ""):
            _protocol.write(payload)
            _protocol.flush()
        else:
            _protocol.write(payload.decode("utf-8"))
            _protocol.flush()


def _clear_active_owner(instance: Instance) -> None:
    global _active_owner
    owner = (instance.instance_id, instance.generation, id(instance))
    with _owner_lock:
        if _active_owner == owner:
            _active_owner = None


def _install_running_tracker() -> None:
    """Report which instance thread actually holds ``runner_context._lock`` so the Host measures
    true execution time per instance rather than time spent waiting in the lock queue."""
    orig_acquire = runner_context.acquire

    def tracked_acquire(ctx):
        global _active_owner
        orig_acquire(ctx)
        if len(runner_context._stack) == 1:
            thread = threading.current_thread()
            if isinstance(thread, Instance) and not thread.stopped:
                owner = (thread.instance_id, thread.generation, id(thread))
                changed = False
                with _owner_lock:
                    if _active_owner != owner:
                        _active_owner = owner
                        changed = True
                if changed:
                    emit({"id": thread.instance_id, "op": "running"}, thread)
            else:
                cleared = False
                with _owner_lock:
                    if _active_owner is not None:
                        _active_owner = None
                        cleared = True
                if cleared:
                    emit({"op": "idle"})

    runner_context.acquire = tracked_acquire


def _unlink_quiet(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _write_text_retry(path: Path, text: str, *, attempts: int = 6, base_delay: float = 0.01) -> None:
    for attempt in range(attempts):
        try:
            write_text_atomic(path, text, encoding="utf-8")
            return
        except OSError as error:
            if not is_transient_io_error(error) or attempt + 1 >= attempts:
                raise
            time.sleep(base_delay * (attempt + 1))


def _append_line_retry(path: Path, line: str, *, attempts: int = 6, base_delay: float = 0.01) -> None:
    for attempt in range(attempts):
        try:
            with path.open("a", encoding="utf-8") as stream:
                stream.write(line)
            return
        except OSError as error:
            if not is_transient_io_error(error) or attempt + 1 >= attempts:
                raise
            time.sleep(base_delay * (attempt + 1))


def _retire_feed_files(now: float, key: str, gen: int, scope: str, symbol: str, timeframe: str) -> None:
    if gen <= 0:
        return
    retire_at = now + RETIRE_DELAY_SECONDS
    RETIRED_FILES.append((retire_at, key, gen, feed_file(FEEDS, symbol, timeframe, scope, gen=gen)))
    RETIRED_FILES.append((retire_at, key, gen, forming_file(FEEDS, symbol, timeframe, scope, gen=gen)))


def _reap_retired_files(now: float, instances: dict[str, Instance] | None = None) -> None:
    if not RETIRED_FILES:
        return
    active_pins: set[tuple[str, int]] = set()
    if instances:
        for inst in instances.values():
            for key, gen in inst.need_gens.items():
                active_pins.add((key, gen))
    remaining: deque[tuple[float, str, int, Path]] = deque()
    while RETIRED_FILES:
        retire_at, key, gen, old_path = RETIRED_FILES.popleft()
        if retire_at > now:
            remaining.append((retire_at, key, gen, old_path))
            continue
        if (key, gen) in active_pins or (key in READY and FEED_GEN.get(key) == gen):
            remaining.append((now + 5.0, key, gen, old_path))
            continue
        _unlink_quiet(old_path)
    RETIRED_FILES.extend(remaining)


def _enrich_security_crash(msg: str, line_no: int | None, crash_dir: Path, crash_token: str) -> tuple[str, int | None, dict]:
    """Attach isolated per-child crash details and retry classification when a security child dies."""
    crash_match = _SEC_CRASH_RE.search(msg)
    if crash_match is None and not ("Security process" in msg and "died unexpectedly" in msg):
        return msg, line_no, {}
    sec_id = crash_match.group(1) if crash_match is not None else None
    crash = read_child_crash(crash_dir, crash_token, sec_id)
    deterministic = bool(crash and crash.get("deterministic"))
    summary = str(crash["summary"]).strip() if crash and crash.get("summary") else ""
    extra: dict[str, object] = {
        "securityChildCrash": True,
        "deterministicScriptError": deterministic,
    }
    if summary:
        extra["securityChildDetail"] = msg
        msg = summary[:2000]
        if line_no is None and isinstance(crash, dict) and isinstance(crash.get("line"), int):
            line_no = crash["line"]
    return msg, line_no, extra


class _SmokeSecurityError(RuntimeError):
    def __init__(self, message: str, line_no: int | None):
        super().__init__(message)
        self.line_no = line_no


def _forming_io_lock(key: str) -> threading.Lock:
    with _forming_lock:
        return _forming_io_locks.setdefault(key, threading.Lock())


def _flush_forming(keys: set[str]) -> None:
    """Serialize dirty secondary forming writes/unlinks per key so threads never overwrite newer ticks."""
    if not keys:
        return
    for key in sorted(keys):
        with _forming_lock:
            state = _forming_feeds.get(key)
            if state is None or not state[2]:
                continue
            io_lock = _forming_io_locks.setdefault(key, threading.Lock())
        with io_lock:
            with _forming_lock:
                state = _forming_feeds.get(key)
                if state is None or not state[2]:
                    continue
                path, row, _dirty, ver = state
                _forming_feeds[key] = (path, row, False, ver)
            try:
                if row is None:
                    path.unlink(missing_ok=True)
                else:
                    write_text_atomic(path, _dumps_text(row) + "\n", encoding="utf-8")
            except OSError:
                with _forming_lock:
                    cur = _forming_feeds.get(key)
                    if cur is not None and cur[3] == ver:
                        _forming_feeds[key] = (cur[0], cur[1], True, cur[3])


def number(value):
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, (int, float)) and math.isfinite(value):
        return float(value)
    return None


# The script's na colour, in meta records and colour rows: that output, or that bar of it, draws nothing (Pine). A null
# in a colour row is a part the script gave no colour for, or a row from before the colour started to vary: the meta's.
NA_COLOR = "na"
META_COLORS = ("color", "textcolor", "colorup", "colordown", "wickcolor", "bordercolor")


def color_channel(value, kind: str):
    """One row of a dynamic colour channel (PyneCore's encoding, but na is ``NA_COLOR``, not null); a gradient fill's
    is [top value, bottom value, top colour, bottom colour]."""
    if isinstance(value, NA):
        return NA_COLOR
    if isinstance(value, tuple):
        if kind == "fill":
            top, bottom, *colors = value
            return [number(top), number(bottom), *(color_channel(part, kind) for part in colors)]
        return [color_channel(part, kind) for part in value]
    return viz.color_str(value)


def drawing_changes(before: dict, after: dict) -> dict:
    """Per family, the drawings made or changed since ``before`` and the ids gone (both ``{family: {id: drawing}}``):
    a script that redraws its newest drawings on each bar sends those, not every drawing it keeps."""
    changes = {}
    for family, items in after.items():
        old = before.get(family, {})
        made = [item for key, item in items.items() if old.get(key) != item]
        gone = [key for key in old if key not in items]
        if made or gone:
            changes[family] = {"set": made, "drop": gone}
    return changes


def candle(bar: dict, closed: bool) -> OHLCV:
    volume = bar["volume"]
    return OHLCV(timestamp=bar["time"], open=bar["open"], high=bar["high"], low=bar["low"], close=bar["close"],
                 volume=float("nan") if volume is None else volume, is_closed=closed)


@contextmanager
def isolated(root: Path | None):
    """Import a script fresh with its project on the path. Modules of the project leave
    ``sys.modules`` afterwards, so the importing instance alone holds its copy (two projects'
    ``utils.py`` never mix, two instances of one project never share module state);
    third-party packages stay shared."""
    with _imports:
        importlib.invalidate_caches()
        before = set(sys.modules)
        libs_before = len(script._registered_libraries) if isinstance(getattr(script, "_registered_libraries", None), list) else None
        resolved_root = root.resolve() if root is not None else None
        if resolved_root is not None:
            sys.path.insert(0, str(resolved_root))
        try:
            yield
        finally:
            if libs_before is not None and isinstance(getattr(script, "_registered_libraries", None), list):
                del script._registered_libraries[libs_before:]
            if resolved_root is not None:
                sys.path.remove(str(resolved_root))
                for name in set(sys.modules) - before:
                    mod = sys.modules.get(name)
                    if mod is None:
                        continue
                    origin = getattr(mod, "__file__", None)
                    if origin:
                        try:
                            if Path(origin).resolve().is_relative_to(resolved_root):
                                del sys.modules[name]
                                continue
                        except OSError:
                            pass
                    mod_paths = getattr(mod, "__path__", None)
                    if mod_paths:
                        try:
                            if any(Path(p).resolve().is_relative_to(resolved_root) for p in mod_paths):
                                del sys.modules[name]
                        except OSError:
                            pass


def script_line(error: BaseException, path: Path, root: Path | None) -> tuple[str | None, int | None]:
    """Return ``(relative_file, line)`` for an error inside the indicator script or any module under ``root``."""
    resolved_path = path.resolve()
    resolved_root = root.resolve() if root is not None else None

    def _match(filename: str | None) -> tuple[bool, str | None]:
        if not filename:
            return False, None
        try:
            candidate = Path(filename).resolve()
        except OSError:
            return False, None
        if candidate == resolved_path:
            if resolved_root is not None and candidate.is_relative_to(resolved_root):
                return True, candidate.relative_to(resolved_root).as_posix()
            return True, None
        if resolved_root is not None and candidate.is_relative_to(resolved_root):
            return True, candidate.relative_to(resolved_root).as_posix()
        return False, None

    if isinstance(error, SyntaxError) and error.lineno:
        matched, rel = _match(error.filename)
        return (rel if matched else None), error.lineno
    for frame in reversed(traceback.extract_tb(error.__traceback__)):
        matched, rel = _match(frame.filename)
        if matched:
            return rel, frame.lineno
    return None, None


def _scrub_json(value):
    """Normalize non-finite floats (NaN/Inf) and PyneCore NA objects into JSON-safe ``None`` recursively."""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, NA):
        return None
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _scrub_json(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub_json(item) for item in value]
    if isinstance(value, tuple):
        return [_scrub_json(item) for item in value]
    if isinstance(value, Color):
        return viz.color_str(value)
    if isinstance(value, Enum):
        return _scrub_json(value.value)
    return value


_PYNE_RUNTIME_HINTS: tuple[tuple[type[BaseException], tuple[str, ...], str], ...] = (
    (
        TypeError,
        (
            "list indices must be integers or slices, not float",
            "slice indices must be integers or None",
            "'float' object cannot be interpreted as an integer",
            "can't multiply sequence by non-int of type 'float'",
        ),
        "in @pyne files, Pine int and bare int(x) return float; "
        "use array.get/array.set or `from builtins import int as py_int` / `builtins.int(x)`",
    ),
    (
        TypeError,
        (
            "unsupported operand type(s) for -: 'float' and 'NoneType'",
            "unsupported operand type(s) for -: 'NoneType' and 'float'",
        ),
        "PyneCore's float tolerance rewrites `x == None` / `x != None` to subtraction; use `x is None` / `x is not None`",
    ),
    (
        TypeError,
        (
            "unsupported operand type(s) for -: 'str'",
            "unsupported operand type(s) for -: 'tuple'",
            "unsupported operand type(s) for -: 'Color'",
            "not supported between instances of 'float' and 'datetime.timedelta'",
        ),
        "PyneCore's float tolerance rewrites `<`/`<=`/`>`/`>=` to `a - b`; "
        "use `operator.lt`/`le`/`gt`/`ge` or compare numeric keys",
    ),
    (
        TypeError,
        ("safe_int() takes 1 positional argument", "safe_float() takes 1 positional argument"),
        "bare `int()`/`float()` are rewritten to 1-arg safe_int/safe_float; use `builtins.int(...)` / `builtins.float(...)`",
    ),
    (
        TypeError,
        ("'NA' object is not iterable", "for //: 'NA'", "for ** or pow(): 'NA'", "unary +: 'NA'", "not 'NA'"),
        "bare `na` (NA(None)) lacks some Python operators; initialize numeric vars with `na(float)` or guard with `nz(x, 0)`",
    ),
    (
        AttributeError,
        ("'str' object has no attribute 'value'",),
        "PyneCore requires Color objects (`color.Color(\"#RRGGBB\")`, `color.rgb(...)`, `color.*`), "
        "not raw hex strings, and `input.color(...)` for color inputs",
    ),
    (
        IndexError,
        ("Slice stop index out of range!", "Negative indices not supported in slice!"),
        "direct subscripting on `pynecore.lib` attributes (e.g. `line.all[-1]`, `syminfo.ticker[:3]`) is rewritten as a Series; "
        "assign to a local variable first (`items = line.all; items[-1]`)",
    ),
    (
        TypeError,
        ("missing 1 required positional argument", "required positional argument"),
        "stateful/`ta.*` calls in class methods, dynamic callees (`fns[k](...)`), or forward-called capturing inner functions "
        "in `main()` break PyneCore state injection; use module-level functions and explicit calls/params",
    ),
    (
        SyntaxError,
        ("assignment expression cannot be used in a comprehension iterable expression",),
        "bind the comprehension iterable expression (containing `!=` or `if`/`or`) to a local variable before the comprehension",
    ),
    (
        SyntaxError,
        ("from __future__ imports must occur at the beginning of the file",),
        "remove `from __future__ import annotations` when using `request.security*` or `@script.strategy`",
    ),
    (
        ValueError,
        ("cannot convert float NaN to integer",),
        "guard missing values with `if not na(x):` or `nz(x, 0)` before converting to int",
    ),
    (
        ModuleNotFoundError,
        ("No module named '_pyne_script_",),
        "returning a @udt from request.security() in a multi-file indicator cannot be unpickled; "
        "return a plain tuple `(a, b, ...)` instead",
    ),
)


def _format_script_error(error: BaseException, path: Path, root: Path | None) -> tuple[str, int | None, str | None]:
    rel_file, line_no = script_line(error, path, root)
    base_msg = f"{type(error).__name__}: {error}"
    for exc_type, tokens, hint in _PYNE_RUNTIME_HINTS:
        if isinstance(error, exc_type) and any(token in base_msg for token in tokens):
            base_msg += f" (PyneCore hint: {hint})"
            break
    is_helper = rel_file is not None and root is not None and (root / rel_file).resolve() != path.resolve()
    msg = f"{rel_file}: {base_msg}" if is_helper else base_msg
    return msg[:2000], line_no, rel_file


def _merge_signal_payloads(
    prev_data: dict | None,
    prev_delta: bool,
    next_data: dict | None,
    next_delta: bool,
) -> tuple[dict | None, bool]:
    """Coalesce two queued ``signal_forming`` payloads without dropping delta events or metadata."""
    if not next_delta:
        return next_data, False
    if prev_data is None:
        return next_data, next_delta
    if next_data is None:
        return prev_data, prev_delta
    merged_events: dict[str, list] = {}
    for ch, items in (prev_data.get("events") or {}).items():
        if isinstance(items, list):
            merged_events[str(ch)] = list(items)
    for ch, items in (next_data.get("events") or {}).items():
        if isinstance(items, list):
            merged_events.setdefault(str(ch), []).extend(items)
    merged: dict = {"events": merged_events}
    for key in ("status", "channelNames", "aliases"):
        prev_map = prev_data.get(key)
        next_map = next_data.get(key)
        if isinstance(prev_map, dict) or isinstance(next_map, dict):
            merged[key] = {**(prev_map or {}), **(next_map or {})}
    return merged, prev_delta


class Series:
    def __init__(self, syminfo: dict, bars: dict, replay: bool = False, scope: str = ""):
        self.syminfo = syminfo
        self.replay = replay
        self.scope = scope
        self.time: list[int] = list(bars["time"])
        self.close_time: list[int] = list(bars["closeTime"])
        self.open: list[float] = list(bars["open"])
        self.high: list[float] = list(bars["high"])
        self.low: list[float] = list(bars["low"])
        self.close: list[float] = list(bars["close"])
        self.volume: list[float | None] = list(bars["volume"])
        self.forming: dict | None = None
        self.forming_seq: int | None = None
        self.instances: dict[str, Instance] = {}

    def _trim(self) -> None:
        drop = len(self.time) - MAX_BARS
        if drop > 0:
            del self.time[:drop]
            del self.close_time[:drop]
            del self.open[:drop]
            del self.high[:drop]
            del self.low[:drop]
            del self.close[:drop]
            del self.volume[:drop]

    def append_bar(self, bar: dict) -> None:
        self.time.append(bar["time"])
        self.close_time.append(bar["closeTime"])
        self.open.append(bar["open"])
        self.high.append(bar["high"])
        self.low.append(bar["low"])
        self.close.append(bar["close"])
        self.volume.append(bar["volume"])
        self._trim()

    def append_bars(self, rows: list[dict]) -> None:
        self.time.extend(row["time"] for row in rows)
        self.close_time.extend(row["closeTime"] for row in rows)
        self.open.extend(row["open"] for row in rows)
        self.high.extend(row["high"] for row in rows)
        self.low.extend(row["low"] for row in rows)
        self.close.extend(row["close"] for row in rows)
        self.volume.extend(row["volume"] for row in rows)
        self._trim()


class Instance(threading.Thread):
    def __init__(self, instance_id: str, generation: int, series: Series, path: Path, root: Path | None,
                 params: dict, *, signals_data: dict | None = None):
        super().__init__(daemon=True, name=instance_id)
        self.raw_params = dict(params)
        params = dict(params)
        view = params.pop(visible.VIEW, None)  # the chart's visible range, for a script that reads it
        self.instance_id, self.generation, self.series, self.path, self.root, self.params = \
            instance_id, generation, series, path, root, params  # generation: the Host's run of the id
        self._q_cond = threading.Condition()
        self._q: deque = deque()
        self.hist_time: list[int] = list(series.time)
        self.hist_close_time: list[int] = list(series.close_time)
        self.hist_open: list[float] = list(series.open)
        self.hist_high: list[float] = list(series.high)
        self.hist_low: list[float] = list(series.low)
        self.hist_close: list[float] = list(series.close)
        self.hist_volume: list[float | None] = list(series.volume)
        self.forming = series.forming  # the real-time bar the run starts with, if the market is open
        self.forming_seq = series.forming_seq
        bar_opens = [*self.hist_time, *([self.forming["time"]] if self.forming else [])]
        self.range = None if view is None else visible.Range(view, bar_opens)
        self.signals_data = signals_data
        self.signal_ctx = pine_signals.SignalContext(signals_data, bar_opens)
        self.value_cols: dict[str, list] = {}
        self.color_cols: dict[str, list] = {}
        self.row_count: int = 0
        self.times: list[int] = []
        self.drawings = None
        self.overlay = False
        self.behind_chart = True  # Pine's default for indicator() and strategy()
        self.no_scale = False  # indicator(scale=scale.none): its own scale, not shown
        self.format = "inherit"  # the script's indicator(format=...), which plots without their own take
        self.precision: int | None = None
        self.calc_bars_count: int | None = None
        self.context = None
        self.needs: set[str] = set()  # other (symbol, timeframe) feeds, "SYMBOL@TF"
        self.need_gens: dict[str, int] = {}  # key -> immutable generation observed on READY
        self.stopped = False
        self._sec_lock = threading.Lock()
        self._sec_states: list[dict] = []
        self.queued = 0  # real-time bars handed to this instance (by the command thread) ...
        self.done = 0  # ... and handled (by this thread): the difference is waiting

    def register_sec_states(self, sec_states: dict) -> None:
        with self._sec_lock:
            self._sec_states.append(sec_states)
            already_stopped = self.stopped
        if already_stopped:
            self._signal_sec_states([sec_states])

    @staticmethod
    def _signal_sec_states(groups: list[dict]) -> None:
        for group in groups:
            for state in list(group.values()):
                for attr in ("stop_event", "advance_event", "done_event", "data_ready"):
                    ev = getattr(state, attr, None)
                    if ev is not None:
                        try:
                            ev.set()
                        except (OSError, ValueError, BrokenPipeError):
                            pass

    # Rows and colors are accumulated directly into columnar lists inside this runner's run state,
    # eliminating per-bar dict allocation and O(N*K) transposition in ``columns()``.
    def read_row(self, values: dict):
        idx = self.row_count
        v_cols = self.value_cols
        for key, value in values.items():
            col = v_cols.get(key)
            if col is None:
                col = [None] * idx
                v_cols[key] = col
            col.append(number(value))
        if len(v_cols) > len(values):
            for col in v_cols.values():
                if len(col) == idx:
                    col.append(None)
        dyn = lib._viz_dyn
        c_cols = self.color_cols
        if dyn or c_cols:
            plot_meta = lib._plot_meta
            for key, value in dyn.items():
                col = c_cols.get(key)
                if col is None:
                    col = [None] * idx
                    c_cols[key] = col
                col.append(color_channel(value, plot_meta[key].kind))
            if len(c_cols) > len(dyn):
                for col in c_cols.values():
                    if len(col) == idx:
                        col.append(None)
        self.row_count = idx + 1

    def meta_record(self, meta) -> dict:
        """A meta record as sent: PyneCore's, with the script's na colours as ``NA_COLOR`` (PyneCore drops them like
        colours not given), and ``format`` its own, else the script's (Pine's format.inherit)."""
        record = _scrub_json(viz.serialize_meta(meta))
        for field in META_COLORS:
            if isinstance(getattr(meta, field), NA):
                record[field] = NA_COLOR
        if record.get("format", "inherit") == "inherit":
            record["format"] = self.format
        if record.get("precision") is None and self.precision is not None:
            record["precision"] = self.precision
        record["overlay"] = bool(self.overlay or record.get("force_overlay"))
        return record

    def columns(self, op: str) -> dict:
        message = {
            "id": self.instance_id,
            "op": op,
            "time": self.times,
            "values": self.value_cols,
            "colors": self.color_cols,
        }
        if op == "replace":
            message["overlay"] = self.overlay
            message["behindChart"] = self.behind_chart
            message["noScale"] = self.no_scale
        if op == "replace" or lib._plot_meta_new:
            message["meta"] = [self.meta_record(meta) for meta in lib._plot_meta.values()]
            lib._plot_meta_new.clear()
        if any(module._registry for module in _DRAWING_MODULES) or self.drawings:
            snapshot = _scrub_json(viz.drawings_snapshot())
            del snapshot["t"]
            drawings = {family: {item["id"]: item for item in items} for family, items in snapshot.items()}
            if op == "replace" or self.drawings is None:
                message["drawings"] = snapshot
            elif drawings != self.drawings:
                message["drawingChanges"] = drawing_changes(self.drawings, drawings)
            self.drawings = drawings
        self.value_cols, self.color_cols, self.times, self.row_count = {}, {}, [], 0
        return message

    def feed(self):
        """History in slices: this thread keeps the engine lock across bars for ``SLICE_SECONDS``
        (no run-state swap per bar), then lets the other instances take a turn, so a new window
        delays live rows elsewhere by one slice at most. Live bars release it after each bar."""
        held, until = False, 0.0
        h_time = self.hist_time or ()
        h_close_time = self.hist_close_time or ()
        h_open = self.hist_open or ()
        h_high = self.hist_high or ()
        h_low = self.hist_low or ()
        h_close = self.hist_close or ()
        h_volume = self.hist_volume or ()
        last_history_time = h_time[-1] if h_time else None
        nan = float("nan")
        try:
            for ts, close_ts, o, h, lo, c, v in zip(h_time, h_close_time, h_open, h_high, h_low, h_close, h_volume):
                if self.stopped:
                    return
                if held and time.monotonic() > until:
                    runner_context.release()
                    held = False
                    self.give_way()
                elif not held:
                    runner_context.acquire(self.context)
                    held, until = True, time.monotonic() + SLICE_SECONDS
                intrabars.closing(ts, close_ts)
                yield OHLCV(timestamp=ts, open=o, high=h, low=lo, close=c,
                            volume=nan if v is None else v, is_closed=True)
        finally:
            if held:
                runner_context.release()
        if last_history_time is not None:
            self.signal_ctx.mark_closed(last_history_time)
        self.hist_time = []
        self.hist_close_time = []
        self.hist_open = []
        self.hist_high = []
        self.hist_low = []
        self.hist_close = []
        self.hist_volume = []
        LIVE.add(self)
        yield LIVE_TRANSITION
        if self.forming is not None:
            # TradingView's dataset ends with the real-time bar: its barstate.islast output (drawings)
            # is in the replace, its row follows as the update (marked initial so watchdog doesn't double-pop).
            bar, seq, self.forming, self.forming_seq = self.forming, self.forming_seq, None, None
            if self.range is not None:
                self.range.bar(bar["time"])
            intrabars.closing(bar["time"], bar["closeTime"])
            yield candle(bar, False)
            with runner_context.inside(self.context):
                replace = self.columns("replace")
                self.times.append(bar["time"])
                self.read_row(lib._plot_data)
                update = self.columns("update")
                update["initial"] = True
                if seq is not None:
                    update["seq"] = seq
            emit(replace, self)  # written outside the engine lock: other instances keep stepping
            emit(update, self)
            _clear_active_owner(self)
        else:
            with runner_context.inside(self.context):
                replace = self.columns("replace")
            emit(replace, self)
            _clear_active_owner(self)
        while True:
            item = self._pop()
            if self.stopped or item is _STOP:
                return
            if item[0] == "signal_stage":
                self.signal_ctx.merge_delta(item[1])
                continue
            if item[0] == "batch":
                rows = item[1]
                if rows:
                    if self.signal_ctx.append_bar(rows[0]["time"]):
                        emit({"id": self.instance_id, "op": "needs_restart", "reason": "signal_reattribution"}, self)
                        _clear_active_owner(self)
                        return
                    for row in rows[1:]:
                        self.signal_ctx.append_bar(row["time"])
                _flush_forming(self.needs)
                held, until = False, 0.0
                try:
                    for bar in rows:
                        if self.stopped:
                            return
                        if held and time.monotonic() > until:
                            runner_context.release()
                            held = False
                            self.give_way()
                        elif not held:
                            runner_context.acquire(self.context)
                            held, until = True, time.monotonic() + SLICE_SECONDS
                        if self.range is not None:
                            self.range.bar(bar["time"])
                        intrabars.closing(bar["time"], bar["closeTime"])
                        yield candle(bar, True)
                finally:
                    if held:
                        runner_context.release()
                if rows:
                    self.signal_ctx.mark_closed(rows[-1]["time"])
                with runner_context.inside(self.context):
                    message = self.columns("append")
                emit(message, self)
                _clear_active_owner(self)
                self.done += 1
                continue
            if item[0] == "signal_forming":
                _, bar, seq, updated_signals, is_delta, skipped = item
                if is_delta:
                    self.signal_ctx.merge_delta(updated_signals)
                else:
                    self.signals_data = updated_signals
                    self.signal_ctx.update(updated_signals)
                _flush_forming(self.needs)
                if self.range is not None:
                    self.range.bar(bar["time"])
                if self.signal_ctx.append_bar(bar["time"]):
                    emit({"id": self.instance_id, "op": "needs_restart", "reason": "signal_reattribution"}, self)
                    _clear_active_owner(self)
                    return
                intrabars.closing(bar["time"], bar["closeTime"])
                yield candle(bar, False)
                with runner_context.inside(self.context):
                    self.times.append(bar["time"])
                    self.read_row(lib._plot_data)
                    message = self.columns("update")
                    if seq is not None:
                        message["seq"] = seq
                    if skipped:
                        message["skipped"] = skipped
                emit(message, self)
                _clear_active_owner(self)
                self.done += 1
                continue
            bar, closed, seq, skipped = item
            _flush_forming(self.needs)
            if self.range is not None:
                self.range.bar(bar["time"])
            if self.signal_ctx.append_bar(bar["time"]):
                emit({"id": self.instance_id, "op": "needs_restart", "reason": "signal_reattribution"}, self)
                _clear_active_owner(self)
                return
            intrabars.closing(bar["time"], bar["closeTime"])
            yield candle(bar, closed)
            if closed:
                self.signal_ctx.mark_closed(bar["time"])
            with runner_context.inside(self.context):
                if not closed:
                    self.times.append(bar["time"])
                    self.read_row(lib._plot_data)
                message = self.columns("append" if closed else "update")
                if not closed and seq is not None:
                    message["seq"] = seq
                if skipped:
                    message["skipped"] = skipped
            emit(message, self)
            _clear_active_owner(self)
            self.done += 1

    def push(self, bar: dict, closed: bool, seq: int | None) -> None:
        """Enqueue a live bar or forming tick, coalescing consecutive pending forming ticks in O(1)."""
        with self._q_cond:
            if (
                not closed
                and self._q
                and self._q[-1] is not _STOP
                and self._q[-1][0] not in ("batch", "signal_forming", "signal_stage")
                and not self._q[-1][1]
            ):
                _, _, prev_seq, prev_skipped = self._q[-1]
                next_seq = seq if seq is not None else prev_seq
                self._q[-1] = (bar, False, next_seq, prev_skipped + 1)
            else:
                self._q.append((bar, closed, seq, 0))
                self.queued += 1
            self._q_cond.notify()

    def push_signal_forming(
        self,
        bar: dict,
        seq: int | None,
        updated_signals: dict | None,
        *,
        delta: bool = False,
    ) -> None:
        """Enqueue a targeted forming-bar recompute, coalescing consecutive pending signal updates."""
        with self._q_cond:
            if (
                self._q
                and self._q[-1] is not _STOP
                and self._q[-1][0] == "signal_forming"
            ):
                _, _, prev_seq, prev_signals, prev_delta, prev_skipped = self._q[-1]
                merged_signals, merged_delta = _merge_signal_payloads(
                    prev_signals, prev_delta, updated_signals, delta,
                )
                next_seq = seq if seq is not None else prev_seq
                self._q[-1] = ("signal_forming", bar, next_seq, merged_signals, merged_delta, prev_skipped + 1)
            else:
                self._q.append(("signal_forming", bar, seq, updated_signals, delta, 0))
                self.queued += 1
            self._q_cond.notify()

    def push_signal_stage(self, delta_signals: dict | None) -> None:
        """Stage incremental signals before upcoming replay bar(s) without running a bar step."""
        with self._q_cond:
            self._q.append(("signal_stage", delta_signals))
            self._q_cond.notify()

    def push_batch(self, bars: list[dict]) -> None:
        """Enqueue a catch-up batch of closed bars as one step."""
        with self._q_cond:
            self._q.append(("batch", bars))
            self.queued += 1
            self._q_cond.notify()

    def _pop(self):
        with self._q_cond:
            while not self._q:
                self._q_cond.wait()
            return self._q.popleft()

    def give_way(self) -> None:
        """Between history slices: real-time bars and pending catalog describes are handled first
        (the lock is not fair, so this thread would otherwise take it straight back), for one slice at most."""
        until = time.monotonic() + SLICE_SECONDS
        while time.monotonic() < until and (
            _describe_waiting > 0 or any(other.queued != other.done for other in list(LIVE))
        ):
            time.sleep(0.001)

    @property
    def crash_token(self) -> str:
        return f"{self.instance_id}-{self.generation}"

    def run(self):
        bars = self.feed()
        crash_dir = FEEDS / "_crashes"
        try:
            info = self.series.syminfo
            syminfo = SymInfo(prefix=info["prefix"], description=info["description"], ticker=info["ticker"],
                              currency=info["currency"], basecurrency=info["basecurrency"], period=info["period"],
                              type=info["type"], mintick=info["mintick"], pricescale=info["pricescale"],
                              pointvalue=1, mincontract=1, opening_hours=[], session_starts=[], session_ends=[],
                              timezone=info["timezone"])
            history_through = self.hist_close_time[-1] if self.hist_close_time else 0
            provider = TalyxFeed(config=TalyxFeedConfig(
                directory=str(FEEDS), history_through=history_through,
                replay=self.series.replay, scope=self.series.scope,
                crash_dir=str(crash_dir), crash_token=self.crash_token))
            provider.history_ends_dataset = self.forming is None  # a closed market: its last bar is islast
            # Pine's last_bar_index and last_bar_time on historical bars: the dataset's last bar (the real-time
            # one when the market is open); PyneCore's live run would report each bar as its own last.
            last = {}
            if self.hist_time:
                final_time = self.forming["time"] if self.forming is not None else self.hist_time[-1]
                last = {"last_bar_time": final_time,
                        "last_bar_index": len(self.hist_time) - (0 if self.forming else 1)}
            intrabars.serve(provider)
            visible.use(self.range)
            pine_signals.use(self.signal_ctx)
            with isolated(self.root):
                # Children warm up over the chart's whole window (or the script's calc_bars_count tail below),
                # not PyneCore's default 500 bars.
                start = datetime.fromtimestamp(self.hist_time[0] / 1000, UTC).replace(tzinfo=None) \
                    if self.hist_time else None
                runner = ScriptRunner(self.path, bars, syminfo, inputs=self.params, live=True,
                                      lossless_prices=True, lossless_volume=True, chart_provider_name="talyx",
                                      chart_provider_instance=provider, time_from=start, **last)
                self.overlay = bool(runner.script.overlay)
                self.behind_chart = bool(runner.script.behind_chart)
                self.no_scale = runner.script.scale is lib.scale.none
                self.format = str(runner.script.format)
                self.precision = runner.script.precision
                raw_calc_bars = getattr(runner.script, "calc_bars_count", None)
                self.calc_bars_count = int(raw_calc_bars) if isinstance(raw_calc_bars, int) and raw_calc_bars > 0 else None
                if (
                    self.calc_bars_count is not None
                    and self.hist_time
                    and getattr(runner, "_script_timeframe", None) is None
                ):
                    hist_len = len(self.hist_time)
                    total_bars = hist_len + (1 if self.forming is not None else 0)
                    if total_bars > self.calc_bars_count:
                        skip = min(hist_len, total_bars - self.calc_bars_count)
                        if skip > 0:
                            self.hist_time = self.hist_time[skip:]
                            self.hist_close_time = self.hist_close_time[skip:]
                            self.hist_open = self.hist_open[skip:]
                            self.hist_high = self.hist_high[skip:]
                            self.hist_low = self.hist_low[skip:]
                            self.hist_close = self.hist_close[skip:]
                            self.hist_volume = self.hist_volume[skip:]
                            first_ms = (
                                self.hist_time[0]
                                if self.hist_time
                                else (self.forming["time"] if self.forming is not None else 0)
                            )
                            runner._time_from = datetime.fromtimestamp(first_ms / 1000, UTC).replace(tzinfo=None)
                            runner.last_bar_index = total_bars - skip - 1
                            sliced_opens = [*self.hist_time, *([self.forming["time"]] if self.forming is not None else [])]
                            self.signal_ctx = pine_signals.SignalContext(self.signals_data, sliced_opens)
                            pine_signals.use(self.signal_ctx)
                # Every context's child follows the chart's observations (TALYX's patch).
                modules = [runner.script_module, *(sys.modules[main.__module__] for _title, main
                                                  in script._registered_libraries if main.__module__ in sys.modules)]
                for module in modules:
                    for context in (getattr(module, "__security_contexts__", None) or {}).values():
                        context["authoritative_observations"] = True
                self.prefetch(runner, syminfo)
            self.context = runner._talyx_context
            for result in runner.run_iter():
                with runner_context.inside(self.context):
                    self.times.append(result[0].timestamp)
                    self.read_row(result[1])
        except BaseException as error:  # a script's error ends this instance only
            extra: dict = {}
            if isinstance(error, MissingData):
                msg = str(error)[:2000]
                line_no, rel_file = None, None
            else:
                msg, line_no, rel_file = _format_script_error(error, self.path, self.root)
                msg, line_no, extra = _enrich_security_crash(msg, line_no, crash_dir, self.crash_token)
            emit({"id": self.instance_id, "op": "error",
                  "code": "missing_data" if isinstance(error, MissingData) else "script_error",
                  "message": msg,
                  "line": line_no,
                  **extra,
                  **({"errorFile": rel_file} if rel_file else {}),
                  **({"series": error.series} if isinstance(error, MissingData) and error.series else {})}, self)
        finally:
            bars.close()  # here, not when the collector gets to it in another thread: a run that stopped holds no lock
            pine_signals.use(None)
            _clear_active_owner(self)
            cleanup_child_crashes(crash_dir, self.crash_token)
            with self._sec_lock:
                self._sec_states.clear()
            LIVE.discard(self)

    def prefetch(self, runner: ScriptRunner, syminfo: SymInfo) -> None:
        """Pairs known before the run are asked for at once, so Chart gets them ready side by
        side; PyneCore resolves contexts one after another and each waits in ``need``."""
        # A hint only: correctness never depends on it (``need`` asks again); it saves seconds when Market is slow.
        known = runner.list_data_requirements(chart_symbol=f"{syminfo.prefix}:{syminfo.ticker}",
                                              chart_tf=str(syminfo.period))
        pairs = [*known.same_symbol_other_tf, *known.cross_symbol]
        if len({(item.symbol, item.timeframe) for item in pairs}) > MAX_CONTEXTS:
            return  # the run stops at the limit in ``need``
        emitted = False
        scope = self.series.scope
        for item in pairs:
            if _sec_key(scope, item.symbol, item.timeframe) not in READY:
                emit({"id": self.instance_id, "op": "need", "scope": scope, "symbol": item.symbol,
                      "timeframe": item.timeframe,
                      **({"calc_bars_count": self.calc_bars_count} if self.calc_bars_count else {})}, self)
                emitted = True
        if emitted:
            _clear_active_owner(self)

    def need(self, symbol: str, timeframe: str) -> int:
        """Another symbol's or timeframe's bars, when PyneCore resolves a context: Chart is asked
        and this instance's thread waits until they are written, Chart says why it cannot
        supply them, or the time runs out. Returns the active immutable generation."""
        scope = self.series.scope
        key = _sec_key(scope, symbol, timeframe)
        if key not in self.needs and len(self.needs) >= MAX_CONTEXTS:
            raise MissingData(f"request.security({symbol!r}, {timeframe!r}): a script can request at most "
                              f"{MAX_CONTEXTS} symbol and timeframe pairs", [symbol, timeframe, "too_many", MAX_CONTEXTS])
        self.needs.add(key)
        with _feeds:
            FAILED.pop(key, None)
        emit({"id": self.instance_id, "op": "need", "scope": scope, "symbol": symbol, "timeframe": timeframe,
              **({"calc_bars_count": self.calc_bars_count} if self.calc_bars_count else {})}, self)
        _clear_active_owner(self)
        deadline = time.monotonic() + NEED_SECONDS
        with unlocked(), _feeds:
            while key not in READY:
                if self.stopped:
                    raise MissingData("stopped")
                if key in FAILED:
                    raise MissingData(FAILED[key])
                if time.monotonic() >= deadline:
                    raise MissingData(f"request.security({symbol!r}, {timeframe!r}): Market sent no bars within "
                                      f"{NEED_SECONDS:.0f} seconds", [symbol, timeframe, "no_bars", round(NEED_SECONDS)])
                _feeds.wait(deadline - time.monotonic())
            gen = FEED_GEN.get(key, 0)
            self.need_gens[key] = gen
            return gen

    def stop(self):
        with _out:
            self.stopped = True
        with self._sec_lock:
            groups = list(self._sec_states)
        if groups:
            self._signal_sec_states(groups)
        _clear_active_owner(self)
        LIVE.discard(self)
        with self._q_cond:
            self._q.clear()
            self._q.append(_STOP)
            self._q_cond.notify_all()
        with _feeds:
            _feeds.notify_all()


ALERT_CONDITION = "alertcondition:"  # row key prefix of an alertcondition's value (1, 0, or null for na)


def alertcondition(condition=None, title=None, message=None):
    """PyneCore's ``alertcondition`` records nothing; here each bar's value goes into the row,
    so an alert can use it (TradingView: an alert on the condition)."""
    if lib._lib_semaphore:
        return
    lib._plot_data[ALERT_CONDITION + (title or "Alert")] = None if lib.is_na(condition) else int(bool(condition))


def input_value(value):
    """An input's default or option as JSON, in the form PyneCore takes it back as a param: a colour as
    ``#RRGGBBAA`` (``Color(text)``), an enum member as its value (``Enum(value)``)."""
    if value is None or isinstance(value, NA):
        return None
    if isinstance(value, Color):
        return viz.color_str(value)
    if isinstance(value, Enum):
        return input_value(value.value)
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def describe(path: Path, root: Path | None) -> dict:
    global _describe_waiting
    with _describe_wait_lock:
        _describe_waiting += 1
    try:
        with isolated(root):
            # PyneCore collects inputs in one module dict and clears it in the indicator decorator; a script whose
            # request.security reads history (``close[1]``) leaves its inputs there after that, and the next script described
            # in this process listed them as its own.
            script.inputs.clear()
            try:
                declaration = import_script(path).main.script
            finally:
                script.inputs.clear()
    finally:
        with _describe_wait_lock:
            _describe_waiting = max(0, _describe_waiting - 1)

    def options(value):
        # An enum input without options offers every member (Pine's input.enum)
        choices = value.options or (list(type(value.defval)) if value.input_type == "enum" and isinstance(value.defval, Enum) else None)
        return [input_value(item) for item in choices] if choices else None

    def bound(value):
        return value if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None

    return {"title": declaration.title, "shortTitle": declaration.shorttitle or declaration.title,
            "overlay": bool(declaration.overlay),
            "inputs": [{"id": key.removesuffix("__global__"), "title": value.title or key, "type": value.input_type,
                        "default": input_value(value.defval), "min": bound(value.minval), "max": bound(value.maxval),
                        "step": bound(value.step), "options": options(value), "group": value.group,
                        "tooltip": value.tooltip} for key, value in declaration.inputs.items()]}


SMOKE_BARS = 260
SMOKE_START_MS = 1_767_225_600_000  # 2026-01-01T00:00:00Z
SMOKE_STEP_MS = 3_600_000           # 1h


def _smoke_tf_ms(tf: str) -> int:
    text = str(tf or "").strip()
    if text.isdigit():
        return max(60_000, int(text) * 60_000)
    match = re.fullmatch(r"(\d+)(mo|[smhdwySMHDWY])", text)
    if match:
        n = max(1, int(match.group(1)))
        unit = match.group(2)
        if unit in {"s", "S"}:
            return n * 1_000
        if unit == "m":
            return n * 60_000
        if unit in {"h", "H"}:
            return n * 3_600_000
        if unit in {"d", "D"}:
            return n * 86_400_000
        if unit in {"w", "W"}:
            return n * 7 * 86_400_000
        if unit in {"mo", "M"}:
            return n * 30 * 86_400_000
        if unit in {"y", "Y"}:
            return n * 365 * 86_400_000
    upper = text.upper()
    if upper == "D":
        return 86_400_000
    if upper == "W":
        return 7 * 86_400_000
    if text in {"M", "mo"}:
        return 30 * 86_400_000
    if upper == "Y":
        return 365 * 86_400_000
    return SMOKE_STEP_MS


def _smoke_rows_for_tf(base_rows: list[tuple[int, int, float, float, float, float, float]], tf: str) -> list[tuple[int, int, float, float, float, float, float]]:
    step = _smoke_tf_ms(tf)
    if step == SMOKE_STEP_MS:
        return base_rows
    if step < SMOKE_STEP_MS:
        parts = min(12, max(2, SMOKE_STEP_MS // step))
        sub_step = SMOKE_STEP_MS // parts
        rows: list[tuple[int, int, float, float, float, float, float]] = []
        for ts, _close_ts, o, h, lo, c, v in base_rows:
            sub_v = v / parts
            for idx in range(parts):
                s_ts = ts + idx * sub_step
                s_close = ts + (idx + 1) * sub_step if idx + 1 < parts else ts + SMOKE_STEP_MS
                s_o = o + (c - o) * (idx / parts)
                s_c = o + (c - o) * ((idx + 1) / parts)
                s_h = h if idx == 0 else max(s_o, s_c)
                s_l = lo if idx == parts - 1 else min(s_o, s_c)
                rows.append((s_ts, s_close, s_o, s_h, s_l, s_c, sub_v))
        return rows
    buckets: list[tuple[int, int, float, float, float, float, float]] = []
    for ts, _close_ts, o, h, lo, c, v in base_rows:
        bucket_start = (ts // step) * step
        if buckets and buckets[-1][0] == bucket_start:
            b_start, _b_close, b_o, b_h, b_l, _b_c, b_v = buckets[-1]
            buckets[-1] = (b_start, bucket_start + step, b_o, max(b_h, h), min(b_l, lo), c, b_v + v)
        else:
            buckets.append((bucket_start, bucket_start + step, o, h, lo, c, v))
    # For long HTFs (e.g. D/W/M), prepend synthetic warmup bars before the chart window so HTF TA indicators warm up.
    if buckets and len(buckets) < 40:
        first_start, _first_close, first_o, _fh, _fl, _fc, _fv = buckets[0]
        needed = 40 - len(buckets)
        warmup: list[tuple[int, int, float, float, float, float, float]] = []
        px = first_o
        for back in range(needed, 0, -1):
            w_start = first_start - back * step
            w_o = max(10.0, px - math.sin(back * 0.25) * 1.4)
            w_c = max(10.0, w_o + math.cos(back * 0.3) * 1.2)
            w_h = max(w_o, w_c) + 1.1
            w_l = max(5.0, min(w_o, w_c) - 1.1)
            warmup.append((w_start, w_start + step, w_o, w_h, w_l, w_c, 12_000.0))
            px = w_c
        buckets = warmup + buckets
    return buckets


def smoke(path: Path, root: Path | None) -> dict:
    """Run the script on ~260 synthetic 1h OHLCV bars + 1 forming tick (zero network, including local synthetic
    request.security feeds, default param round-trip, and wire JSON verification)."""
    times = [SMOKE_START_MS + index * SMOKE_STEP_MS for index in range(SMOKE_BARS)]
    base_rows: list[tuple[int, int, float, float, float, float, float]] = []
    price = 100.0
    for index, ts in enumerate(times):
        # Multi-swing wave + trend shifts so 200-bar ATR/MA, 50-bar pivots, BOS/CHoCH, and OB branches execute.
        drift = math.sin(index * 0.08) * 1.6 + math.cos(index * 0.23) * 1.1 + (0.6 if (index // 45) % 2 == 0 else -0.55)
        open_px = max(10.0, price)
        close_px = max(10.0, open_px + drift)
        high_px = max(open_px, close_px) + 0.8 + (index % 5) * 0.25
        low_px = max(5.0, min(open_px, close_px) - 0.8 - (index % 4) * 0.25)
        vol = 1000.0 + (index % 7) * 150.0
        base_rows.append((ts, ts + SMOKE_STEP_MS, open_px, high_px, low_px, close_px, vol))
        price = close_px
    forming_ts = times[-1] + SMOKE_STEP_MS
    forming_close = max(10.0, price + 0.4)
    forming_row = (forming_ts, forming_ts + SMOKE_STEP_MS, price, max(price, forming_close) + 0.5,
                   max(5.0, min(price, forming_close) - 0.5), forming_close, 450.0)

    def synth_bars():
        for ts, close_ts, open_px, high_px, low_px, close_px, vol in base_rows:
            intrabars.closing(ts, close_ts)
            yield OHLCV(timestamp=ts, open=open_px, high=high_px, low=low_px, close=close_px, volume=vol, is_closed=True)
        yield LIVE_TRANSITION
        f_ts, f_close_ts, f_o, f_h, f_l, f_c, f_v = forming_row
        intrabars.closing(f_ts, f_close_ts)
        yield OHLCV(timestamp=f_ts, open=f_o, high=f_h, low=f_l, close=f_c, volume=f_v, is_closed=False)

    # Round-trip default params exactly like Chart's real attachment path (_with_default_params).
    desc = describe(path, root)
    smoke_inputs = {item["id"]: item["default"] for item in desc["inputs"] if item["default"] is not None}

    syminfo = SymInfo(
        prefix="SYNTH", description="Synthetic", ticker="TEST/USDT",
        currency="USDT", basecurrency="TEST", period="60", type="crypto",
        mintick=0.01, pricescale=100, pointvalue=1, mincontract=1,
        opening_hours=[], session_starts=[], session_ends=[], timezone="UTC",
    )
    bars_gen = synth_bars()
    visible.use(visible.Range({"bars": SMOKE_BARS + 1}, [*times, forming_ts]))
    pine_signals.use(pine_signals.SignalContext({}, [*times, forming_ts]))
    thread = threading.current_thread()
    previous_need = getattr(thread, "need", None)
    try:
        with tempfile.TemporaryDirectory(prefix="talyx-smoke-", ignore_cleanup_errors=True) as smoke_dir:
            smoke_path = Path(smoke_dir)
            written: set[tuple[str, str]] = set()

            def smoke_need(symbol: str, timeframe: str) -> None:
                key = (symbol, timeframe)
                if key in written:
                    return
                written.add(key)
                rows = _smoke_rows_for_tf(base_rows, timeframe)
                target = feed_file(smoke_path, symbol, timeframe)
                target.parent.mkdir(parents=True, exist_ok=True)
                lines = [
                    row_line("c", {"time": ts, "closeTime": close_ts, "open": o, "high": h, "low": lo, "close": c, "volume": v})
                    for ts, close_ts, o, h, lo, c, v in rows
                ]
                write_text_atomic(target, "".join(_dumps_text(line) + "\n" for line in lines), encoding="utf-8")

            smoke_crash_dir = smoke_path / "_crashes"
            thread.need = smoke_need
            provider = TalyxFeed(config=TalyxFeedConfig(
                directory=str(smoke_path), history_through=times[-1] + SMOKE_STEP_MS, replay=False,
                crash_dir=str(smoke_crash_dir), crash_token="smoke",
            ))
            provider.history_ends_dataset = False
            intrabars.serve(provider)
            with isolated(root):
                script.inputs.clear()
                try:
                    runner = ScriptRunner(
                        path, bars_gen, syminfo, inputs=smoke_inputs, live=True,
                        lossless_prices=True, lossless_volume=True,
                        chart_provider_name="talyx", chart_provider_instance=provider,
                        last_bar_time=forming_ts, last_bar_index=SMOKE_BARS,
                    )
                    modules = [runner.script_module, *(sys.modules[main.__module__] for _title, main
                                                      in script._registered_libraries if main.__module__ in sys.modules)]
                    for module in modules:
                        for context in (getattr(module, "__security_contexts__", None) or {}).values():
                            context["authoritative_observations"] = True
                finally:
                    script.inputs.clear()
            seen_outputs: dict[str, bool] = {}  # output_id -> has any finite non-na value
            drawings_summary: dict[str, int] = {}
            bar_count = 0
            run_it = runner.run_iter()
            try:
                for _bar, plot_data in run_it:
                    bar_count += 1
                    with runner_context.inside(runner._talyx_context):
                        for key, raw_val in plot_data.items():
                            if key.startswith(ALERT_CONDITION):
                                continue
                            val = number(raw_val)
                            seen_outputs[key] = seen_outputs.get(key, False) or (val is not None)
                        for key, raw_col in lib._viz_dyn.items():
                            color_channel(raw_col, lib._plot_meta[key].kind)
                        if lib._plot_meta_new:
                            meta_records = [_scrub_json(viz.serialize_meta(meta)) for meta in lib._plot_meta.values()]
                            _dumps_bytes(meta_records)
                            lib._plot_meta_new.clear()
                with runner_context.inside(runner._talyx_context):
                    meta_records = [_scrub_json(viz.serialize_meta(meta)) for meta in lib._plot_meta.values()]
                    _dumps_bytes(meta_records)
                    if any(module._registry for module in _DRAWING_MODULES):
                        snapshot = _scrub_json(viz.drawings_snapshot())
                        if isinstance(snapshot, dict):
                            snapshot.pop("t", None)
                            _dumps_bytes(snapshot)
                            drawings_summary = {
                                str(family): len(items)
                                for family, items in snapshot.items()
                                if isinstance(items, list) and items
                            }
            except BaseException as error:
                msg, line_no, _rel = _format_script_error(error, path, root)
                enriched_msg, enriched_line, extra = _enrich_security_crash(msg, line_no, smoke_crash_dir, "smoke")
                if extra:
                    raise _SmokeSecurityError(enriched_msg, enriched_line) from error
                raise
            finally:
                run_it.close()
                bars_gen.close()
            outputs = list(seen_outputs.keys())
            all_na = [key for key, has_finite in seen_outputs.items() if not has_finite]
            return {"bars": bar_count, "outputs": outputs, "allNaOutputs": all_na, "drawings": drawings_summary}
    finally:
        if previous_need is None:
            if hasattr(thread, "need"):
                delattr(thread, "need")
        else:
            thread.need = previous_need
        bars_gen.close()
        intrabars.serve(None)
        visible.use(None)
        pine_signals.use(None)


def _replace_secondary_feed(
    message: dict,
    instances: dict[str, Instance],
) -> None:
    """Publish a secondary feed replacement into a brand-new immutable generation file and restart stale readers."""
    _reap_retired_files(time.monotonic(), instances)
    scope = str(message.get("scope") or "")
    symbol, timeframe = message["symbol"], message["timeframe"]
    key = _sec_key(scope, symbol, timeframe)
    prev_gen = FEED_GEN.get(key, 0)
    new_gen = prev_gen + 1
    path = feed_file(FEEDS, symbol, timeframe, scope, gen=new_gen)
    fpath = forming_file(FEEDS, symbol, timeframe, scope, gen=new_gen)
    lines = [["h", message["file"], message["count"]], *(row_line("c", bar) for bar in message["tail"])]
    try:
        _write_text_retry(path, "".join(_dumps_text(line) + "\n" for line in lines))
    except OSError as exc:
        sys.stderr.write(f"Pine worker failed to write secondary feed {path.name}: {exc}\n")
        sys.stderr.flush()
        with _feeds:
            READY.discard(key)
            FAILED[key] = f"Failed to write secondary feed cache ({exc})"
            _feeds.notify_all()
        return
    with _forming_io_lock(key):
        if message["forming"] is not None:
            frow = row_line("f", message["forming"])
            with _forming_lock:
                prev = _forming_feeds.get(key)
                ver = (prev[3] + 1) if prev is not None else 1
                _forming_feeds[key] = (fpath, frow, False, ver)
            try:
                _write_text_retry(fpath, _dumps_text(frow) + "\n")
            except OSError:
                with _forming_lock:
                    cur = _forming_feeds.get(key)
                    if cur is not None and cur[3] == ver:
                        _forming_feeds[key] = (cur[0], cur[1], True, cur[3])
        else:
            with _forming_lock:
                _forming_feeds.pop(key, None)
            _unlink_quiet(fpath)
    with _feeds:
        FEED_GEN[key] = new_gen
        FAILED.pop(key, None)
        READY.add(key)
        stale = [
            inst
            for inst in instances.values()
            if inst.need_gens.get(key) is not None
            and inst.need_gens[key] < new_gen
            and (scope != "" or not inst.series.replay)
        ]
        _feeds.notify_all()
    _retire_feed_files(time.monotonic(), key, prev_gen, scope, symbol, timeframe)
    for inst in stale:
        emit({"id": inst.instance_id, "op": "needs_restart", "reason": "secondary_replaced"}, inst)
        inst.stop()
        instances.pop(inst.instance_id, None)
        inst.series.instances.pop(inst.instance_id, None)


def main() -> None:
    global FEEDS
    sys.setswitchinterval(0.0005)
    if hasattr(sys.stderr, "reconfigure"):
        try:
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except OSError:
            pass
    lib.alertcondition = alertcondition  # before any script imports it
    visible.install()
    intrabars.install()
    pine_signals.install()
    _install_running_tracker()
    FEEDS = Path(sys.argv[1])
    shutil.rmtree(FEEDS, ignore_errors=True)  # an earlier process's feeds: this one is handed each again
    FEEDS.mkdir(parents=True, exist_ok=True)
    os.environ["TALYX_PINE_CRASH_DIR"] = str(FEEDS / "_crashes")
    for site in reversed(sys.argv[2:]):
        sys.path.insert(0, site)
    ready = READY
    series: dict[str, Series] = {}
    instances: dict[str, Instance] = {}
    # The protocol moves off the standard handles: on Windows a pending read on the stdin pipe
    # blocks every child process creation (request.security children would hang), and scripts'
    # prints never reach the protocol.
    global _protocol
    commands = os.fdopen(os.dup(0), "rb")
    _protocol = os.fdopen(os.dup(1), "wb")
    os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    emit({"op": "ready"})
    for line in commands:
        if RETIRED_FILES:
            _reap_retired_files(time.monotonic(), instances)
        message = orjson.loads(line)
        op = message["op"]
        if op == "series":
            old = series.pop(message["series"], None)
            for instance in old.instances.values() if old else ():
                instance.stop()
                instances.pop(instance.instance_id, None)
            series[message["series"]] = Series(
                message["syminfo"],
                message["bars"],
                bool(message.get("replay", False)),
                str(message.get("scope") or ""),
            )
        elif op == "start":  # a new instance, or one starting again (the old run stops)
            old = instances.pop(message["id"], None)
            if old is not None:
                old.series.instances.pop(old.instance_id, None)
                old.stop()
            root = Path(message["root"]).resolve() if message["root"] else None
            target = series[message["series"]]
            instance = Instance(
                message["id"], message["run"], target, Path(message["path"]), root, message["params"],
                signals_data=message.get("signals"),
            )
            target.instances[instance.instance_id] = instances[instance.instance_id] = instance
            instance.start()
        elif op == "signal_update":
            instance = instances.get(message["id"])
            if instance is not None and not instance.stopped:
                updated_signals = message.get("signals")
                if message.get("stage"):
                    instance.push_signal_stage(updated_signals)
                else:
                    event_time = message.get("eventTime")
                    target = instance.series
                    forming = target.forming
                    if (
                        forming is not None
                        and event_time is not None
                        and event_time >= forming["time"]
                    ):
                        instance.push_signal_forming(
                            forming,
                            target.forming_seq,
                            updated_signals,
                            delta=bool(message.get("delta")),
                        )
                    else:
                        emit({"id": instance.instance_id, "op": "needs_restart", "reason": "forming_gone"}, instance)
                        instance.stop()
        elif op == "bar":
            target = series[message["series"]]
            bar, closed, seq = message["bar"], message["closed"], message.get("seq")
            if closed:
                target.append_bar(bar)
                target.forming = None
                target.forming_seq = None
            else:
                target.forming = bar
                target.forming_seq = seq
            for instance in target.instances.values():
                instance.push(bar, closed, seq)
        elif op == "bars":
            target = series[message["series"]]
            rows = message["bars"]
            if rows:
                target.append_bars(rows)
                target.forming = None
                target.forming_seq = None
                for instance in target.instances.values():
                    instance.push_batch(rows)
        elif op == "stop":
            instance = instances.pop(message["id"], None)
            if instance is not None:
                instance.series.instances.pop(instance.instance_id, None)
                instance.stop()
        elif op == "drop":
            dropped = series.pop(message["series"], None)
            for instance in dropped.instances.values() if dropped else ():
                instances.pop(instance.instance_id, None)
                instance.stop()
        elif op == "feed":
            # Another symbol's or timeframe's bars: each replace writes a new immutable generation file
            # so active children never race an in-place overwrite. Forming ticks flush lazily per generation.
            if message["kind"] == "replace":
                _replace_secondary_feed(message, instances)
            else:
                scope = str(message.get("scope") or "")
                symbol, timeframe = message["symbol"], message["timeframe"]
                key = _sec_key(scope, symbol, timeframe)
                gen = FEED_GEN.get(key, 0)
                if gen <= 0:
                    continue
                path = feed_file(FEEDS, symbol, timeframe, scope, gen=gen)
                fpath = forming_file(FEEDS, symbol, timeframe, scope, gen=gen)
                if message["closed"]:
                    bar = message["bar"]
                    try:
                        _append_line_retry(path, _dumps_text(row_line("c", bar)) + "\n")
                    except OSError as exc:
                        sys.stderr.write(f"Pine worker failed to append secondary bar to {path.name}: {exc}\n")
                        sys.stderr.flush()
                        continue
                    with _forming_io_lock(key):
                        clear_file = False
                        ver = 0
                        with _forming_lock:
                            cur = _forming_feeds.get(key)
                            if cur is not None and cur[1] is not None and cur[1][1] <= bar["time"]:
                                ver = cur[3] + 1
                                _forming_feeds[key] = (fpath, None, False, ver)
                                clear_file = True
                        if clear_file:
                            try:
                                fpath.unlink(missing_ok=True)
                            except OSError:
                                with _forming_lock:
                                    cur = _forming_feeds.get(key)
                                    if cur is not None and cur[3] == ver:
                                        _forming_feeds[key] = (cur[0], cur[1], True, cur[3])
                else:
                    frow = row_line("f", message["bar"])
                    with _forming_lock:
                        prev = _forming_feeds.get(key)
                        ver = (prev[3] + 1) if prev is not None else 1
                        _forming_feeds[key] = (fpath, frow, True, ver)
        elif op == "feed_drop":
            # The Host let the feed go (its file stays until retired after grace or replaced): a run that asks
            # for it again waits for that history.
            scope = str(message.get("scope") or "")
            symbol, timeframe = message["symbol"], message["timeframe"]
            key = _sec_key(scope, symbol, timeframe)
            with _feeds:
                ready.discard(key)
                prev_gen = FEED_GEN.get(key, 0)
            with _forming_lock:
                _forming_feeds.pop(key, None)
            _retire_feed_files(time.monotonic(), key, prev_gen, scope, symbol, timeframe)
        elif op == "feed_failed":
            # Chart cannot supply a feed: instances waiting for it fail with why, running ones too.
            scope = str(message.get("scope") or "")
            key = _sec_key(scope, message["symbol"], message["timeframe"])
            with _feeds:
                ready.discard(key)
                FAILED[key] = message["message"]
                _feeds.notify_all()
            with _forming_lock:
                _forming_feeds.pop(key, None)
            for instance in [item for item in instances.values() if key in item.needs]:
                emit({"id": instance.instance_id, "op": "error", "code": "missing_data", "message": message["message"],
                      "line": None}, instance)
                instance.stop()
        elif op == "describe":
            request_id = message["request"]
            script_path = Path(message["path"])
            root = Path(message["root"]).resolve() if message["root"] else None

            def _run_describe(req=request_id, path=script_path, project_root=root):
                try:
                    emit({"reply": req, "ok": describe(path, project_root)})
                except BaseException as error:  # the script cannot load; say why
                    msg, line_no, rel_file = _format_script_error(error, path, project_root)
                    emit({"reply": req, "error": msg, "line": line_no,
                          **({"errorFile": rel_file} if rel_file else {})})

            threading.Thread(target=_run_describe, daemon=True, name=f"describe-{request_id}").start()
        elif op == "smoke":
            request_id = message["request"]
            script_path = Path(message["path"])
            root = Path(message["root"]).resolve() if message["root"] else None

            def _run_smoke(req=request_id, path=script_path, project_root=root):
                try:
                    emit({"reply": req, "ok": smoke(path, project_root)})
                except _SmokeSecurityError as error:
                    emit({"reply": req, "error": str(error), "line": error.line_no})
                except BaseException as error:  # runtime failure during synthetic smoke run
                    msg, line_no, rel_file = _format_script_error(error, path, project_root)
                    emit({"reply": req, "error": msg, "line": line_no,
                          **({"errorFile": rel_file} if rel_file else {})})

            threading.Thread(target=_run_smoke, daemon=True, name=f"smoke-{request_id}").start()


if __name__ == "__main__":
    main()
