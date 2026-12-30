"""Cross-platform MetaTrader 5 MQL5 background service bridge client and terminal discovery.

Talks to the precompiled ``TALYXBridge.ex5`` MQL5 Service over an isolated per-terminal
directory under ``<FILE_COMMON>/talyx_mt5_bridge/<terminalHash>/`` using atomic JSON
envelopes and fixed-width ``TXB1`` binary payloads read zero-copy with ``numpy.fromfile``.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import plistlib
import struct
import sys
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import numpy as np
from talyx_sdk.i18n import t

from ..common import MarketError
from . import mt5_worker as _mt5_worker
from .mt5_helpers import _off_error, _translate_worker_message
from .mt5_worker import _write_ticks_parquet, is_portable_terminal

logger = logging.getLogger(__name__)

BRIDGE_PROTOCOL_VERSION = 1
BRIDGE_ROOT_NAME = "talyx_mt5_bridge"
BRIDGE_SERVICE_FILENAME = "TALYXBridge.ex5"

HEARTBEAT_STALE_MS = 3_000
LIVE_SUB_TTL_MS = 10_000
LIVE_SUB_REFRESH_MS = 4_000

TXB1_MAGIC = b"TXB1"
TXB1_HEADER_STRUCT = struct.Struct("<4sHHQ")
TXB1_HEADER_SIZE = TXB1_HEADER_STRUCT.size  # 16 bytes
TXB1_KIND_RATES = 1
TXB1_KIND_TICKS_QUOTE = 2
TXB1_KIND_TICKS_TRADE = 3
_MAX_BIN_ROWS = 50_000_000

RATES_DTYPE = np.dtype(
    [
        ("time_sec", "<i8"),
        ("open", "<f8"),
        ("high", "<f8"),
        ("low", "<f8"),
        ("close", "<f8"),
        ("tick_volume", "<f8"),
        ("real_volume", "<f8"),
        ("spread", "<i4"),
        ("pad", "<i4"),
    ],
    align=False,
)
TICKS_QUOTE_DTYPE = np.dtype(
    [
        ("time_msc", "<i8"),
        ("bid", "<f8"),
        ("ask", "<f8"),
        ("flags", "<i4"),
        ("pad", "<i4"),
    ],
    align=False,
)
TICKS_TRADE_DTYPE = np.dtype(
    [
        ("time_msc", "<i8"),
        ("last", "<f8"),
        ("volume", "<f8"),
        ("flags", "<i4"),
        ("pad", "<i4"),
    ],
    align=False,
)

_KIND_DTYPES: dict[int, np.dtype] = {
    TXB1_KIND_RATES: RATES_DTYPE,
    TXB1_KIND_TICKS_QUOTE: TICKS_QUOTE_DTYPE,
    TXB1_KIND_TICKS_TRADE: TICKS_TRADE_DTYPE,
}

_LIVE_OPS = frozenset({"rates_last", "ticks_last", "ticks_from"})


@dataclass(frozen=True)
class TerminalLayout:
    """Resolved paths for one MetaTrader 5 terminal installation (Windows or macOS Wine)."""

    terminal_path: str
    label: str
    app_path: Path | None = None
    exe_path: Path | None = None
    wine_prefix: Path | None = None
    data_dir: Path | None = None
    data_hash: str | None = None
    terminal_hash: str | None = None
    common_files_dir: Path | None = None
    services_dir: Path | None = None


@dataclass(frozen=True)
class HeartbeatSnapshot:
    """Parsed live heartbeat from ``<bridge_dir>/heartbeat.json``."""

    bridge_dir: Path
    terminal_hash: str
    protocol_version: int
    timestamp_ms: int
    age_ms: int
    fresh: bool
    connected: bool
    data_path: str
    install_path: str
    company: str
    name: str
    build: int
    maxbars: int
    trade_allowed: bool
    server: str
    login: int
    currency: str
    leverage: int
    account_company: str
    trade_mode: int
    server_time_sec: int
    utc_offset_seconds: int
    instance_id: str = ""
    busy: bool = False
    busy_op: str = ""
    busy_req_id: str = ""


def mt5_transport_mode(*, platform: str | None = None) -> Literal["native", "service"]:
    """Return active MT5 transport mode (Windows defaults to ``native``, macOS defaults to ``service``)."""
    override = str(os.environ.get("TALYX_MT5_TRANSPORT") or "").strip().lower()
    if override == "service":
        return "service"
    if override == "native":
        return "native"
    plat = platform or sys.platform
    return "native" if plat == "win32" else "service"


def bundled_bridge_ex5_path() -> Path:
    """Absolute path to the precompiled ``TALYXBridge.ex5`` shipped inside Market."""
    return Path(__file__).resolve().parent / "mt5_bridge" / BRIDGE_SERVICE_FILENAME


def file_sha256(path: Path) -> str | None:
    """Compute lowercase SHA-256 hex digest of ``path``, or ``None`` if absent/unreadable."""
    if not path.is_file():
        return None
    try:
        h = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def normalize_terminal_data_path(raw: str | Path) -> str:
    """Normalize a Windows or macOS-Wine terminal data path identically to ``TALYXBridge.mq5``."""
    text = str(raw).strip().replace("\\", "/")
    while len(text) > 1 and text.endswith("/"):
        text = text[:-1]
    lower = text.lower()
    marker = "/drive_c/"
    idx = lower.find(marker)
    if idx >= 0:
        text = "c:/" + text[idx + len(marker) :]
    elif lower.endswith("/drive_c"):
        text = "c:"
    return text.lower()


def compute_terminal_hash(data_path: str | Path) -> str:
    """Deterministic 16-hex SHA-256 terminal directory hash shared by Python and MQL5."""
    norm = normalize_terminal_data_path(data_path)
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def is_valid_terminal_path(path: str | Path | None, *, platform: str | None = None) -> bool:
    """Platform-aware terminal path validation.

    - Windows: accepts an existing ``.exe`` file.
    - macOS: accepts an existing ``.app`` bundle containing ``Contents/MacOS`` OR a ``terminal64.exe`` file.
    """
    if not path:
        return False
    p = Path(path)
    plat = platform or sys.platform
    if plat == "win32":
        return p.is_file() and p.suffix.lower() == ".exe"
    if plat == "darwin":
        if p.is_dir() and p.suffix.lower() == ".app" and (p / "Contents" / "MacOS").is_dir():
            return True
        return p.is_file() and p.name.lower() == "terminal64.exe"
    return p.is_file() and p.name.lower() == "terminal64.exe"


def normalize_terminal_path_input(path: str | Path | None) -> str:
    """Normalize user-entered terminal path, resolving a terminal folder containing ``terminal64.exe``."""
    raw = str(path or "").strip()
    if not raw:
        return ""
    p = Path(raw)
    if p.is_dir() and p.suffix.lower() != ".app":
        exe = p / "terminal64.exe"
        if exe.is_file():
            return str(exe)
    return raw


# ── Binary v1 (TXB1) reader / writer ─────────────────────────────────────────


def read_txb1_file(path: Path, *, expected_kind: int | None = None) -> tuple[int, np.ndarray]:
    """Read and strictly validate a ``TXB1`` fixed-width binary payload zero-copy via ``numpy.fromfile``."""
    try:
        file_size = path.stat().st_size
    except OSError as exc:
        raise MarketError(
            "source_unavailable",
            t("MetaTrader 5 bridge payload could not be read: {err}", err=str(exc)),
            source_id="mt5",
        ) from exc

    if file_size < TXB1_HEADER_SIZE:
        raise MarketError(
            "source_unavailable",
            t("MetaTrader 5 bridge returned a truncated binary header"),
            source_id="mt5",
        )

    with path.open("rb") as fh:
        raw_hdr = fh.read(TXB1_HEADER_SIZE)
        if len(raw_hdr) != TXB1_HEADER_SIZE:
            raise MarketError(
                "source_unavailable",
                t("MetaTrader 5 bridge returned a truncated binary header"),
                source_id="mt5",
            )
        magic, kind, flags, count = TXB1_HEADER_STRUCT.unpack(raw_hdr)
        if magic != TXB1_MAGIC:
            raise MarketError(
                "source_unavailable",
                t("MetaTrader 5 bridge returned an invalid binary magic header"),
                source_id="mt5",
            )
        if flags != 0:
            raise MarketError(
                "source_unavailable",
                t("MetaTrader 5 bridge returned unsupported binary flags ({flags})", flags=flags),
                source_id="mt5",
            )
        dtype = _KIND_DTYPES.get(kind)
        if dtype is None:
            raise MarketError(
                "source_unavailable",
                t("MetaTrader 5 bridge returned an unknown binary payload kind ({kind})", kind=kind),
                source_id="mt5",
            )
        if expected_kind is not None and kind != expected_kind:
            raise MarketError(
                "source_unavailable",
                t("MetaTrader 5 bridge payload kind mismatch (got {got}, expected {expected})", got=kind, expected=expected_kind),
                source_id="mt5",
            )
        if count > _MAX_BIN_ROWS:
            raise MarketError(
                "source_unavailable",
                t("MetaTrader 5 bridge payload row count exceeds safety limit"),
                source_id="mt5",
            )
        expected_size = TXB1_HEADER_SIZE + count * dtype.itemsize
        if file_size != expected_size:
            raise MarketError(
                "source_unavailable",
                t("MetaTrader 5 bridge binary payload size mismatch"),
                source_id="mt5",
            )
        if count == 0:
            return kind, np.empty(0, dtype=dtype)
        arr = np.fromfile(fh, dtype=dtype, count=count)
        if len(arr) != count:
            raise MarketError(
                "source_unavailable",
                t("MetaTrader 5 bridge binary payload was truncated"),
                source_id="mt5",
            )
        return kind, arr


def write_txb1_file(path: Path, kind: int, rows: np.ndarray) -> None:
    """Atomically write a ``TXB1`` binary payload matching ``TALYXBridge.mq5`` layout."""
    dtype = _KIND_DTYPES.get(kind)
    if dtype is None:
        raise ValueError(f"Unknown TXB1 kind: {kind}")
    arr = np.ascontiguousarray(rows, dtype=dtype)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{uuid.uuid4().hex[:8]}.tmp")
    try:
        with tmp.open("wb") as fh:
            fh.write(TXB1_HEADER_STRUCT.pack(TXB1_MAGIC, kind, 0, len(arr)))
            if len(arr):
                arr.tofile(fh)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


# ── Cross-platform discovery, layout resolution, and process detection ───────


def _read_origin_text(origin: Path) -> str | None:
    try:
        raw = origin.read_bytes()
    except OSError:
        return None
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")) or b"\x00" in raw[:4]:
        text = raw.decode("utf-16", errors="replace")
    else:
        text = raw.decode("utf-8", errors="replace")
    cleaned = text.strip().lstrip("\ufeff")
    return cleaned or None


def _wine_windows_path_to_host(wine_prefix: Path, win_path: str) -> Path | None:
    norm = win_path.strip().replace("\\", "/")
    if len(norm) >= 2 and norm[1] == ":":
        drive = norm[0].lower()
        rest = norm[2:].lstrip("/")
        if drive == "c":
            return wine_prefix / "drive_c" / Path(*[seg for seg in rest.split("/") if seg])
        dosdev = wine_prefix / "dosdevices" / f"{drive}:"
        if dosdev.exists():
            return dosdev / Path(*[seg for seg in rest.split("/") if seg])
    return None


def _app_bundle_id(app_path: Path) -> str | None:
    plist_path = app_path / "Contents" / "Info.plist"
    if not plist_path.is_file():
        return None
    try:
        with plist_path.open("rb") as fh:
            info = plistlib.load(fh)
        bid = info.get("CFBundleIdentifier")
        return str(bid).strip() if isinstance(bid, str) and bid.strip() else None
    except (OSError, ValueError, plistlib.InvalidFileException):
        return None


def _find_wine_terminal_roots(wine_prefix: Path) -> list[Path]:
    """Find ``MetaQuotes/Terminal`` root directories inside a macOS Wine container."""
    drive_c = wine_prefix / "drive_c"
    users_dir = drive_c / "users"
    roots: list[Path] = []
    if not users_dir.is_dir():
        return roots
    for user_dir in sorted(users_dir.iterdir()):
        if not user_dir.is_dir() or user_dir.name.lower() == "public":
            continue
        for rel in (
            Path("AppData") / "Roaming" / "MetaQuotes" / "Terminal",
            Path("Application Data") / "MetaQuotes" / "Terminal",
        ):
            cand = user_dir / rel
            if cand.is_dir():
                roots.append(cand)
    return roots


def _wine_common_files_dir(wine_prefix: Path, terminal_roots: Sequence[Path]) -> Path | None:
    for root in terminal_roots:
        common = root / "Common" / "Files"
        if common.is_dir():
            return common
    if terminal_roots:
        return terminal_roots[0] / "Common" / "Files"
    users_dir = wine_prefix / "drive_c" / "users"
    if users_dir.is_dir():
        for user_dir in sorted(users_dir.iterdir()):
            if user_dir.is_dir() and user_dir.name.lower() != "public":
                return user_dir / "AppData" / "Roaming" / "MetaQuotes" / "Terminal" / "Common" / "Files"
    return None


def _discover_macos_layouts(
    *,
    home: Path | None = None,
    applications_dirs: Sequence[Path] | None = None,
    wine_support_dir: Path | None = None,
) -> list[TerminalLayout]:
    home_dir = home or Path.home()
    app_dirs = list(applications_dirs) if applications_dirs is not None else [
        Path("/Applications"),
        home_dir / "Applications",
    ]
    support_dir = wine_support_dir or (home_dir / "Library" / "Application Support")

    apps: list[tuple[Path, str | None]] = []
    seen_apps: set[str] = set()
    for base in app_dirs:
        if not base.is_dir():
            continue
        try:
            entries = sorted(base.iterdir())
        except OSError:
            continue
        for item in entries:
            if not (item.is_dir() and item.suffix.lower() == ".app" and (item / "Contents" / "MacOS").is_dir()):
                continue
            bundle_id = _app_bundle_id(item)
            if not (
                "metatrader 5" in item.name.lower()
                or (bundle_id or "").lower().startswith("net.metaquotes.wine.")
            ):
                continue
            key = str(item.resolve())
            if key not in seen_apps:
                seen_apps.add(key)
                apps.append((item, bundle_id))

    wine_containers: list[Path] = []
    if support_dir.is_dir():
        try:
            for child in sorted(support_dir.iterdir()):
                if child.is_dir() and child.name.lower().startswith("net.metaquotes.wine."):
                    wine_containers.append(child)
        except OSError:
            pass

    def _match_app_for_container(container: Path) -> Path | None:
        cname = container.name.lower()
        for app_p, bundle_id in apps:
            if bundle_id and bundle_id.lower() == cname:
                return app_p
        suffix = cname.removeprefix("net.metaquotes.wine.").replace(".", "").replace("-", "").replace("_", "")
        for app_p, _bid in apps:
            stem_norm = app_p.stem.lower().replace(" ", "").replace("-", "").replace("_", "")
            if suffix and (suffix in stem_norm or stem_norm in suffix):
                return app_p
        if len(apps) == 1 and len(wine_containers) == 1:
            return apps[0][0]
        return None

    layouts: list[TerminalLayout] = []
    matched_apps: set[str] = set()

    for container in wine_containers:
        app_path = _match_app_for_container(container)
        term_roots = _find_wine_terminal_roots(container)
        common_files = _wine_common_files_dir(container, term_roots)
        by_exe: dict[str, TerminalLayout] = {}

        for t_root in term_roots:
            try:
                children = sorted(t_root.iterdir())
            except OSError:
                continue
            for child in children:
                origin = child / "origin.txt"
                if not origin.is_file():
                    continue
                win_dir = _read_origin_text(origin)
                if not win_dir:
                    continue
                host_dir = _wine_windows_path_to_host(container, win_dir)
                if host_dir is None:
                    continue
                exe = host_dir / "terminal64.exe"
                if not exe.is_file():
                    continue
                key = str(exe).lower()
                by_exe[key] = TerminalLayout(
                    terminal_path=str(exe),
                    label=host_dir.name or (app_path.stem if app_path else "MetaTrader 5"),
                    app_path=app_path,
                    exe_path=exe,
                    wine_prefix=container,
                    data_dir=child,
                    data_hash=child.name,
                    terminal_hash=compute_terminal_hash(child),
                    common_files_dir=common_files,
                    services_dir=child / "MQL5" / "Services",
                )

        # Also scan drive_c/Program Files*/.../terminal64.exe for freshly installed terminals without origin.txt yet.
        for pf in ("Program Files", "Program Files (x86)"):
            pf_dir = container / "drive_c" / pf
            if not pf_dir.is_dir():
                continue
            try:
                sub_dirs = sorted(pf_dir.iterdir())
            except OSError:
                continue
            for sub in sub_dirs:
                exe = sub / "terminal64.exe"
                if not exe.is_file():
                    continue
                key = str(exe).lower()
                if key in by_exe:
                    continue
                portable = is_portable_terminal(exe)
                data_dir = sub if portable else None
                by_exe[key] = TerminalLayout(
                    terminal_path=str(exe),
                    label=sub.name or (app_path.stem if app_path else "MetaTrader 5"),
                    app_path=app_path,
                    exe_path=exe,
                    wine_prefix=container,
                    data_dir=data_dir,
                    data_hash=None,
                    terminal_hash=compute_terminal_hash(data_dir) if data_dir else None,
                    common_files_dir=common_files,
                    services_dir=(data_dir / "MQL5" / "Services") if data_dir else None,
                )

        container_items = list(by_exe.values())
        if len(container_items) == 1 and app_path is not None:
            only = container_items[0]
            matched_apps.add(str(app_path.resolve()))
            layouts.append(
                TerminalLayout(
                    terminal_path=str(app_path),
                    label=app_path.stem,
                    app_path=app_path,
                    exe_path=only.exe_path,
                    wine_prefix=only.wine_prefix,
                    data_dir=only.data_dir,
                    data_hash=only.data_hash,
                    terminal_hash=only.terminal_hash,
                    common_files_dir=only.common_files_dir,
                    services_dir=only.services_dir,
                )
            )
        else:
            if app_path is not None and container_items:
                matched_apps.add(str(app_path.resolve()))
            layouts.extend(container_items)

    # Surface installed .app bundles whose Wine container has not been created yet (before first launch).
    for app_p, _bid in apps:
        if str(app_p.resolve()) not in matched_apps:
            layouts.append(
                TerminalLayout(
                    terminal_path=str(app_p),
                    label=app_p.stem,
                    app_path=app_p,
                    exe_path=None,
                    wine_prefix=None,
                    data_dir=None,
                    data_hash=None,
                    terminal_hash=None,
                    common_files_dir=None,
                    services_dir=None,
                )
            )

    return layouts


@dataclass(frozen=True)
class _MacosProcSnapshot:
    """Single-pass process snapshot for matching running macOS Wine ``terminal64.exe`` instances."""

    pid: int
    joined: str
    wine_prefix: str | None
    env_available: bool


def _snapshot_macos_mt5_processes(
    process_iter: Callable[..., Iterable[Any]] | None = None,
) -> list[_MacosProcSnapshot]:
    import psutil

    iterator = process_iter if process_iter is not None else psutil.process_iter
    snapshots: list[_MacosProcSnapshot] = []
    for proc in iterator(["pid", "name", "cmdline"]):
        try:
            info = proc.info if hasattr(proc, "info") else proc
        except (psutil.AccessDenied, psutil.NoSuchProcess, psutil.ZombieProcess, OSError):
            continue
        if not isinstance(info, dict):
            continue
        raw_pid = info.get("pid")
        if not isinstance(raw_pid, int) or isinstance(raw_pid, bool):
            continue
        raw_cmdline = info.get("cmdline")
        if isinstance(raw_cmdline, (list, tuple)):
            cmdline = raw_cmdline
        elif isinstance(raw_cmdline, str):
            cmdline = [raw_cmdline]
        else:
            cmdline = []
        name = str(info.get("name") or "").lower()
        joined = " ".join(str(part) for part in cmdline).lower()
        if "terminal64.exe" not in joined and "terminal64.exe" not in name:
            continue

        env = None
        if hasattr(proc, "environ"):
            with contextlib.suppress(psutil.AccessDenied, psutil.NoSuchProcess, psutil.ZombieProcess, OSError):
                env = proc.environ()
        else:
            env = info.get("environ")
        env_available = isinstance(env, dict)
        proc_prefix = (
            str(env.get("WINEPREFIX") or "").lower().rstrip("/") or None
            if isinstance(env, dict)
            else None
        )
        snapshots.append(
            _MacosProcSnapshot(
                pid=raw_pid,
                joined=joined,
                wine_prefix=proc_prefix,
                env_available=env_available,
            )
        )
    return snapshots


def _folder_fallback_flags(layouts: Sequence[TerminalLayout]) -> tuple[set[str], Counter[str]]:
    prefixes = {
        str(item.wine_prefix).lower().rstrip("/")
        for item in layouts
        if item.wine_prefix is not None
    }
    folders = Counter(
        item.exe_path.parent.name.lower()
        for item in layouts
        if item.exe_path is not None
    )
    return prefixes, folders


def _match_layout_running_pid(
    layout: TerminalLayout | None,
    terminal_path: str,
    snapshots: Sequence[_MacosProcSnapshot],
    *,
    allow_folder_fallback: bool,
) -> int | None:
    want_prefix = str(layout.wine_prefix).lower().rstrip("/") if (layout and layout.wine_prefix) else None
    want_exe = str(layout.exe_path).lower() if (layout and layout.exe_path) else None
    want_app = str(layout.app_path).lower() if (layout and layout.app_path) else None
    want_folder = layout.exe_path.parent.name.lower() if (layout and layout.exe_path) else None
    want_app_stem = layout.app_path.stem.lower() if (layout and layout.app_path) else Path(terminal_path).stem.lower()

    # Pass 1: exact exe / app / WINEPREFIX matches always take precedence.
    for snap in snapshots:
        if want_exe and want_exe in snap.joined:
            return snap.pid
        if want_app and want_app in snap.joined:
            return snap.pid
        if want_prefix:
            if want_prefix in snap.joined:
                return snap.pid
            if snap.env_available and snap.wine_prefix == want_prefix:
                if not want_folder or want_folder in snap.joined:
                    return snap.pid
        elif want_folder and want_folder in snap.joined:
            return snap.pid
        elif want_app_stem and want_app_stem.replace(" ", "") in snap.joined.replace(" ", ""):
            return snap.pid

    # Pass 2: when proc.environ() is unavailable (e.g. macOS AccessDenied), fall back to folder name if unambiguous.
    if want_prefix and allow_folder_fallback and want_folder:
        for snap in snapshots:
            if not snap.env_available and want_folder in snap.joined:
                return snap.pid
    return None


def _resolve_macos_layout_from_discovered(
    raw: Path,
    layouts: Sequence[TerminalLayout],
) -> TerminalLayout | None:
    want_str = str(raw).rstrip("/\\").lower()
    for item in layouts:
        candidates = [
            item.terminal_path.rstrip("/\\").lower(),
            str(item.app_path).rstrip("/\\").lower() if item.app_path else "",
            str(item.exe_path).rstrip("/\\").lower() if item.exe_path else "",
        ]
        if want_str in candidates:
            return item

    # Direct Wine drive_c/.../terminal64.exe path outside default ~/Library/Application Support
    posix_raw = str(raw).replace("\\", "/")
    idx = posix_raw.lower().find("/drive_c/")
    if idx >= 0 and raw.name.lower() == "terminal64.exe":
        wine_prefix = Path(posix_raw[:idx])
        term_roots = _find_wine_terminal_roots(wine_prefix)
        common_files = _wine_common_files_dir(wine_prefix, term_roots)
        if is_portable_terminal(raw):
            data_dir = raw.parent
            return TerminalLayout(
                terminal_path=str(raw),
                label=raw.parent.name or "MetaTrader 5",
                exe_path=raw,
                wine_prefix=wine_prefix,
                data_dir=data_dir,
                terminal_hash=compute_terminal_hash(data_dir),
                common_files_dir=common_files,
                services_dir=data_dir / "MQL5" / "Services",
            )
        want_parent = str(raw.parent).rstrip("/\\").lower()
        for t_root in term_roots:
            for child in sorted(t_root.iterdir()):
                origin = child / "origin.txt"
                if not origin.is_file():
                    continue
                win_dir = _read_origin_text(origin)
                if not win_dir:
                    continue
                host_dir = _wine_windows_path_to_host(wine_prefix, win_dir)
                if host_dir is not None and str(host_dir).rstrip("/\\").lower() == want_parent:
                    return TerminalLayout(
                        terminal_path=str(raw),
                        label=raw.parent.name or "MetaTrader 5",
                        exe_path=raw,
                        wine_prefix=wine_prefix,
                        data_dir=child,
                        data_hash=child.name,
                        terminal_hash=compute_terminal_hash(child),
                        common_files_dir=common_files,
                        services_dir=child / "MQL5" / "Services",
                    )
        return TerminalLayout(
            terminal_path=str(raw),
            label=raw.parent.name or "MetaTrader 5",
            exe_path=raw,
            wine_prefix=wine_prefix,
            data_dir=None,
            common_files_dir=common_files,
            services_dir=None,
        )

    if raw.suffix.lower() == ".app" and (raw / "Contents" / "MacOS").is_dir():
        return TerminalLayout(
            terminal_path=str(raw),
            label=raw.stem,
            app_path=raw,
        )
    return None


def find_running_macos_terminal_pid(
    terminal_path: str,
    *,
    process_iter: Callable[..., Iterable[Any]] | None = None,
    home: Path | None = None,
    applications_dirs: Sequence[Path] | None = None,
    wine_support_dir: Path | None = None,
) -> int | None:
    """Return PID of the target macOS Wine ``terminal64.exe`` process via ``psutil.process_iter``."""
    layouts = _discover_macos_layouts(
        home=home,
        applications_dirs=applications_dirs,
        wine_support_dir=wine_support_dir,
    )
    layout = _resolve_macos_layout_from_discovered(Path(terminal_path), layouts)
    prefixes, folders = _folder_fallback_flags(layouts)
    want_folder = layout.exe_path.parent.name.lower() if (layout and layout.exe_path) else None
    allow_fallback = (
        len(prefixes) <= 1 or (want_folder is not None and folders.get(want_folder, 0) <= 1)
    )
    snapshots = _snapshot_macos_mt5_processes(process_iter)
    return _match_layout_running_pid(
        layout,
        terminal_path,
        snapshots,
        allow_folder_fallback=allow_fallback,
    )


def find_running_terminal_pid_cross_platform(
    terminal_path: str,
    *,
    platform: str | None = None,
    process_iter: Callable[..., Iterable[Any]] | None = None,
    home: Path | None = None,
    applications_dirs: Sequence[Path] | None = None,
    wine_support_dir: Path | None = None,
) -> int | None:
    """Cross-platform running MT5 terminal PID lookup (Windows Toolhelp32 / macOS psutil)."""
    plat = platform or sys.platform
    if plat == "win32":
        return _mt5_worker.find_running_terminal_pid(terminal_path)
    if plat == "darwin":
        return find_running_macos_terminal_pid(
            terminal_path,
            process_iter=process_iter,
            home=home,
            applications_dirs=applications_dirs,
            wine_support_dir=wine_support_dir,
        )
    return None


def discover_macos_terminals(
    *,
    home: Path | None = None,
    applications_dirs: Sequence[Path] | None = None,
    wine_support_dir: Path | None = None,
    process_iter: Callable[..., Iterable[Any]] | None = None,
) -> list[dict[str, Any]]:
    """Discover installed macOS MetaTrader 5 ``.app`` bundles and Wine container terminals."""
    layouts = _discover_macos_layouts(
        home=home,
        applications_dirs=applications_dirs,
        wine_support_dir=wine_support_dir,
    )
    snapshots = _snapshot_macos_mt5_processes(process_iter) if layouts else []
    prefixes, folders = _folder_fallback_flags(layouts)
    out: list[dict[str, Any]] = []
    for item in layouts:
        want_folder = item.exe_path.parent.name.lower() if item.exe_path is not None else None
        allow_fallback = (
            len(prefixes) <= 1 or (want_folder is not None and folders.get(want_folder, 0) <= 1)
        )
        running = (
            _match_layout_running_pid(
                item,
                item.terminal_path,
                snapshots,
                allow_folder_fallback=allow_fallback,
            )
            is not None
        )
        out.append(
            {
                "path": item.terminal_path,
                "label": item.label,
                "dataHash": item.data_hash,
                "running": running,
                "appPath": str(item.app_path) if item.app_path else None,
                "exePath": str(item.exe_path) if item.exe_path else None,
                "winePrefix": str(item.wine_prefix) if item.wine_prefix else None,
                "commonFilesDir": str(item.common_files_dir) if item.common_files_dir else None,
                "servicesDir": str(item.services_dir) if item.services_dir else None,
            }
        )
    return sorted(out, key=lambda row: (not row["running"], row["label"].lower()))


def discover_terminals_cross_platform(
    *,
    platform: str | None = None,
    home: Path | None = None,
    applications_dirs: Sequence[Path] | None = None,
    wine_support_dir: Path | None = None,
    process_iter: Callable[..., Iterable[Any]] | None = None,
) -> list[dict[str, Any]]:
    """Discover MT5 terminals on the active OS (Windows registry/origin.txt or macOS .app/Wine)."""
    plat = platform or sys.platform
    if plat == "win32":
        return _mt5_worker.discover_terminals()
    if plat == "darwin":
        return discover_macos_terminals(
            home=home,
            applications_dirs=applications_dirs,
            wine_support_dir=wine_support_dir,
            process_iter=process_iter,
        )
    return []


def resolve_terminal_layout(
    terminal_path: str | Path,
    *,
    platform: str | None = None,
    home: Path | None = None,
    applications_dirs: Sequence[Path] | None = None,
    wine_support_dir: Path | None = None,
    appdata: Path | None = None,
) -> TerminalLayout | None:
    """Resolve ``data_dir``, ``common_files_dir``, ``services_dir``, and ``terminal_hash`` for a terminal path."""
    if not terminal_path:
        return None
    plat = platform or sys.platform
    raw = Path(terminal_path)

    if plat == "win32":
        appdata_dir = appdata or (Path(os.environ["APPDATA"]) if os.environ.get("APPDATA") else None)
        common_files = (appdata_dir / "MetaQuotes" / "Terminal" / "Common" / "Files") if appdata_dir else None
        if is_portable_terminal(raw):
            data_dir = raw.parent
            return TerminalLayout(
                terminal_path=str(raw),
                label=raw.parent.name or "MetaTrader 5",
                exe_path=raw,
                data_dir=data_dir,
                data_hash=None,
                terminal_hash=compute_terminal_hash(data_dir),
                common_files_dir=common_files,
                services_dir=data_dir / "MQL5" / "Services",
            )
        target_install = os.path.normcase(os.path.abspath(str(raw.parent)))
        if appdata_dir:
            term_root = appdata_dir / "MetaQuotes" / "Terminal"
            if term_root.is_dir():
                for child in term_root.iterdir():
                    origin = child / "origin.txt"
                    if not origin.is_file():
                        continue
                    origin_dir = _read_origin_text(origin)
                    if origin_dir and os.path.normcase(os.path.abspath(origin_dir)) == target_install:
                        return TerminalLayout(
                            terminal_path=str(raw),
                            label=raw.parent.name or "MetaTrader 5",
                            exe_path=raw,
                            data_dir=child,
                            data_hash=child.name,
                            terminal_hash=compute_terminal_hash(child),
                            common_files_dir=common_files,
                            services_dir=child / "MQL5" / "Services",
                        )
        # Fallback if origin.txt doesn't exist yet (never launched).
        return TerminalLayout(
            terminal_path=str(raw),
            label=raw.parent.name or "MetaTrader 5",
            exe_path=raw,
            data_dir=None,
            data_hash=None,
            terminal_hash=None,
            common_files_dir=common_files,
            services_dir=None,
        )

    # macOS (and generic Wine path layout)
    layouts = _discover_macos_layouts(
        home=home,
        applications_dirs=applications_dirs,
        wine_support_dir=wine_support_dir,
    )
    return _resolve_macos_layout_from_discovered(raw, layouts)


# ── Heartbeat, multi-terminal bridge directory resolution, and bridge status ─


def _now_utc_ms() -> int:
    return int(time.time() * 1000)


def _read_json_retry(path: Path) -> dict[str, Any] | None:
    for attempt in range(3):
        try:
            raw = path.read_text(encoding="utf-8")
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else None
        except FileNotFoundError:
            return None
        except (PermissionError, OSError, ValueError):
            if attempt < 2:
                time.sleep(0.002)
            else:
                return None
    return None


def _parse_heartbeat(bridge_dir: Path, *, now_ms: int | None = None) -> HeartbeatSnapshot | None:
    hb_path = bridge_dir / "heartbeat.json"
    data = _read_json_retry(hb_path)
    if not data:
        return None
    try:
        ts_ms = int(data["timestampMs"])
        proto = int(data.get("protocolVersion") or 0)
    except (KeyError, TypeError, ValueError):
        return None
    clock_ms = _now_utc_ms() if now_ms is None else int(now_ms)
    age_ms = clock_ms - ts_ms
    # Fresh when updated within 3,000 ms (allow small negative clock skew up to 5s).
    fresh = (-5_000 <= age_ms <= HEARTBEAT_STALE_MS)
    return HeartbeatSnapshot(
        bridge_dir=bridge_dir,
        terminal_hash=str(data.get("terminalHash") or bridge_dir.name),
        protocol_version=proto,
        timestamp_ms=ts_ms,
        age_ms=age_ms,
        fresh=fresh,
        connected=bool(data.get("connected", False)),
        data_path=str(data.get("dataPath") or ""),
        install_path=str(data.get("installPath") or ""),
        company=str(data.get("company") or ""),
        name=str(data.get("name") or "MetaTrader 5"),
        build=int(data.get("build") or 0),
        maxbars=int(data.get("maxbars") or 100000),
        trade_allowed=bool(data.get("tradeAllowed", False)),
        server=str(data.get("server") or ""),
        login=int(data.get("login") or 0),
        currency=str(data.get("currency") or "USD"),
        leverage=int(data.get("leverage") or 1),
        account_company=str(data.get("accountCompany") or ""),
        trade_mode=int(data.get("tradeMode") or 0),
        server_time_sec=int(data.get("serverTimeSec") or 0),
        utc_offset_seconds=int(data.get("utcOffsetSeconds") or 0),
        instance_id=str(data.get("instanceId") or ""),
        busy=bool(data.get("busy", False)),
        busy_op=str(data.get("busyOp") or ""),
        busy_req_id=str(data.get("busyReqId") or ""),
    )


def locate_bridge_dir(layout: TerminalLayout) -> Path | None:
    """Resolve the isolated ``<FILE_COMMON>/talyx_mt5_bridge/<terminalHash>/`` directory for ``layout``."""
    if layout.common_files_dir is None:
        return None
    root = layout.common_files_dir / BRIDGE_ROOT_NAME
    if layout.terminal_hash:
        direct = root / layout.terminal_hash
        if (direct / "heartbeat.json").is_file() or direct.is_dir():
            return direct

    want_data_norm = normalize_terminal_data_path(layout.data_dir) if layout.data_dir else None
    want_install_norm = normalize_terminal_data_path(layout.exe_path.parent) if layout.exe_path else None
    want_data_hash = layout.data_hash.lower() if layout.data_hash else None

    index_data = _read_json_retry(root / "index.json")
    terminals_map = index_data.get("terminals") if isinstance(index_data, dict) else None
    if isinstance(terminals_map, dict):
        for thash, entry in terminals_map.items():
            if not isinstance(entry, dict):
                continue
            cand_data = normalize_terminal_data_path(entry.get("dataPath") or "")
            cand_inst = normalize_terminal_data_path(entry.get("installPath") or "")
            if want_data_norm and cand_data == want_data_norm:
                return root / str(thash)
            if want_data_hash and cand_data.endswith("/" + want_data_hash):
                return root / str(thash)
            if not want_data_norm and want_install_norm and cand_inst == want_install_norm:
                return root / str(thash)

    if root.is_dir():
        try:
            for child in sorted(root.iterdir()):
                if not child.is_dir() or len(child.name) != 16:
                    continue
                hb = _parse_heartbeat(child)
                if hb is None:
                    continue
                cand_data = normalize_terminal_data_path(hb.data_path)
                cand_inst = normalize_terminal_data_path(hb.install_path)
                if want_data_norm and cand_data == want_data_norm:
                    return child
                if want_data_hash and cand_data.endswith("/" + want_data_hash):
                    return child
                if not want_data_norm and want_install_norm and cand_inst == want_install_norm:
                    return child
        except OSError:
            pass

    if layout.terminal_hash:
        return root / layout.terminal_hash
    return None


def inspect_bridge_status(
    mode: Literal["native", "service"],
    terminal_path: str | None,
    *,
    platform: str | None = None,
    home: Path | None = None,
    applications_dirs: Sequence[Path] | None = None,
    wine_support_dir: Path | None = None,
    appdata: Path | None = None,
    now_ms: int | None = None,
    bundled_ex5: Path | None = None,
) -> tuple[dict[str, Any], HeartbeatSnapshot | None]:
    """Return ``(bridge_dict, heartbeat_snapshot)`` for ``status_detail("mt5")`` and ``read_source``."""
    if mode == "native":
        return (
            {
                "mode": "native",
                "installed": False,
                "running": False,
                "protocolVersion": None,
                "expectedProtocolVersion": BRIDGE_PROTOCOL_VERSION,
                "needsUpdate": False,
                "servicePath": None,
            },
            None,
        )

    normalized_path = normalize_terminal_path_input(terminal_path) if terminal_path else ""
    layout = (
        resolve_terminal_layout(
            normalized_path,
            platform=platform,
            home=home,
            applications_dirs=applications_dirs,
            wine_support_dir=wine_support_dir,
            appdata=appdata,
        )
        if normalized_path
        else None
    )
    service_path = (layout.services_dir / BRIDGE_SERVICE_FILENAME) if (layout and layout.services_dir) else None
    installed = bool(service_path and service_path.is_file())
    bridge_dir = locate_bridge_dir(layout) if layout else None
    hb = _parse_heartbeat(bridge_dir, now_ms=now_ms) if bridge_dir else None
    running = bool(hb is not None and hb.fresh)
    proto_ver = hb.protocol_version if running and hb is not None else None

    needs_update = False
    if running and proto_ver is not None and proto_ver != BRIDGE_PROTOCOL_VERSION:
        needs_update = True
    elif installed and service_path is not None:
        src_ex5 = bundled_ex5 or bundled_bridge_ex5_path()
        src_hash = file_sha256(src_ex5)
        dst_hash = file_sha256(service_path)
        if src_hash and dst_hash and src_hash != dst_hash:
            needs_update = True

    return (
        {
            "mode": "service",
            "installed": installed,
            "running": running,
            "protocolVersion": proto_ver,
            "expectedProtocolVersion": BRIDGE_PROTOCOL_VERSION,
            "needsUpdate": needs_update,
            "servicePath": str(service_path) if service_path is not None else None,
        },
        hb if running else None,
    )


def install_bridge_plugin(
    terminal_path: str,
    *,
    platform: str | None = None,
    home: Path | None = None,
    applications_dirs: Sequence[Path] | None = None,
    wine_support_dir: Path | None = None,
    appdata: Path | None = None,
    bundled_ex5: Path | None = None,
) -> dict[str, Any]:
    """Copy bundled ``TALYXBridge.ex5`` into the target terminal's ``MQL5/Services/`` directory."""
    src_ex5 = bundled_ex5 or bundled_bridge_ex5_path()
    if not src_ex5.is_file():
        raise MarketError(
            "unavailable",
            t("Bundled MetaTrader 5 connection plugin is missing"),
            source_id="mt5",
        )
    normalized_path = normalize_terminal_path_input(terminal_path)
    if not normalized_path or not is_valid_terminal_path(normalized_path, platform=platform):
        raise MarketError(
            "not_found",
            t("No installed MetaTrader 5 terminal was found on this computer"),
            source_id="mt5",
        )
    layout = resolve_terminal_layout(
        normalized_path,
        platform=platform,
        home=home,
        applications_dirs=applications_dirs,
        wine_support_dir=wine_support_dir,
        appdata=appdata,
    )
    if layout is None or layout.services_dir is None:
        raise MarketError(
            "unavailable",
            t("Start MetaTrader 5 once to initialize its data directory, then install the connection plugin."),
            source_id="mt5",
        )

    dst = layout.services_dir / BRIDGE_SERVICE_FILENAME
    src_hash = file_sha256(src_ex5)
    dst_hash = file_sha256(dst)
    if src_hash is not None and dst_hash == src_hash:
        return {
            "installedPath": str(dst),
            "protocolVersion": BRIDGE_PROTOCOL_VERSION,
            "alreadyUpToDate": True,
        }

    try:
        layout.services_dir.mkdir(parents=True, exist_ok=True)
        payload = src_ex5.read_bytes()
        tmp = dst.with_suffix(f".ex5.{uuid.uuid4().hex[:8]}.tmp")
        try:
            tmp.write_bytes(payload)
            os.replace(tmp, dst)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    except OSError as exc:
        raise MarketError(
            "unavailable",
            t("Could not install MetaTrader 5 connection plugin: {err}", err=str(exc)),
            source_id="mt5",
        ) from exc

    return {
        "installedPath": str(dst),
        "protocolVersion": BRIDGE_PROTOCOL_VERSION,
        "alreadyUpToDate": False,
    }


# ── Async Bridge Service Client (_Mt5Transport implementation) ───────────────


class _BridgeServiceClient:
    """Async file-IPC client communicating with the ``TALYXBridge.ex5`` MQL5 Service."""

    def __init__(
        self,
        *,
        default_timeout: float = 60.0,
        platform: str | None = None,
        home: Path | None = None,
        applications_dirs: Sequence[Path] | None = None,
        wine_support_dir: Path | None = None,
        appdata: Path | None = None,
        now_ms_fn: Callable[[], int] | None = None,
        pid_finder: Callable[[str], int | None] | None = None,
    ):
        self._default_timeout = float(default_timeout)
        self._platform = platform
        self._home = home
        self._applications_dirs = applications_dirs
        self._wine_support_dir = wine_support_dir
        self._appdata = appdata
        self._now_ms = now_ms_fn or _now_utc_ms
        self._pid_finder = pid_finder
        self._sub_state: dict[Path, dict[str, Any]] = {}
        self._last_account: dict[Path, tuple[str, int]] = {}
        self._layout_cache: dict[str, tuple[TerminalLayout, Path]] = {}
        self._session_id = uuid.uuid4().hex
        self._live_seq = 0

    def peek_active_account(self, path: str) -> tuple[str, int] | None:
        """Return ``(server, login)`` from a fresh heartbeat without issuing an RPC, or ``None`` if offline."""
        if not path or not is_valid_terminal_path(path, platform=self._platform):
            return None
        layout = resolve_terminal_layout(
            path,
            platform=self._platform,
            home=self._home,
            applications_dirs=self._applications_dirs,
            wine_support_dir=self._wine_support_dir,
            appdata=self._appdata,
        )
        if layout is None:
            return None
        bridge_dir = locate_bridge_dir(layout)
        if bridge_dir is None:
            return None
        hb = _parse_heartbeat(bridge_dir, now_ms=self._now_ms())
        if hb is None or not hb.fresh:
            return None
        return (hb.server, hb.login)

    def _find_pid(self, path: str) -> int | None:
        if self._pid_finder is not None:
            return self._pid_finder(path)
        return find_running_terminal_pid_cross_platform(
            path,
            platform=self._platform,
            home=self._home,
            applications_dirs=self._applications_dirs,
            wine_support_dir=self._wine_support_dir,
        )

    def _resolve_cached(self, path: str) -> tuple[TerminalLayout, Path | None]:
        cached = self._layout_cache.get(path)
        if cached is not None and cached[1].is_dir():
            return cached
        layout = resolve_terminal_layout(
            path,
            platform=self._platform,
            home=self._home,
            applications_dirs=self._applications_dirs,
            wine_support_dir=self._wine_support_dir,
            appdata=self._appdata,
        )
        if layout is None:
            raise _off_error("mt5_not_found")
        bridge_dir = locate_bridge_dir(layout)
        if bridge_dir is not None and bridge_dir.is_dir():
            self._layout_cache[path] = (layout, bridge_dir)
        return layout, bridge_dir

    def _require_online_bridge(
        self, path: str, *, need_pid: bool = False
    ) -> tuple[TerminalLayout, Path, HeartbeatSnapshot, int | None]:
        if not path or not is_valid_terminal_path(path, platform=self._platform):
            self._layout_cache.pop(path, None)
            raise _off_error("mt5_not_found")
        layout, bridge_dir = self._resolve_cached(path)
        hb = _parse_heartbeat(bridge_dir, now_ms=self._now_ms()) if bridge_dir is not None else None
        if bridge_dir is None or hb is None or not hb.fresh:
            self._layout_cache.pop(path, None)
            pid = self._find_pid(path)
            if pid is None:
                raise _off_error("mt5_not_running")
            service_path = (layout.services_dir / BRIDGE_SERVICE_FILENAME) if layout.services_dir else None
            if not (service_path and service_path.is_file()):
                raise MarketError(
                    "source_unavailable",
                    t("MetaTrader 5 connection plugin is not installed. Install it in Sources."),
                    source_id="mt5",
                    details={"reason": "bridge_not_installed"},
                )
            raise MarketError(
                "source_unavailable",
                t("MetaTrader 5 is running, but TALYXBridge is not started. Start it in MT5 Navigator › Services."),
                source_id="mt5",
                details={"reason": "bridge_not_running"},
            )
        if hb.protocol_version != BRIDGE_PROTOCOL_VERSION:
            raise MarketError(
                "source_unavailable",
                t(
                    "MetaTrader 5 connection plugin version {found} is incompatible (expected {expected}). Update the plugin in Sources.",
                    found=hb.protocol_version,
                    expected=BRIDGE_PROTOCOL_VERSION,
                ),
                source_id="mt5",
                details={
                    "reason": "bridge_protocol_mismatch",
                    "protocolVersion": hb.protocol_version,
                    "expectedProtocolVersion": BRIDGE_PROTOCOL_VERSION,
                },
            )

        acct_sig = (hb.server, hb.login)
        prev_sig = self._last_account.get(bridge_dir)
        if prev_sig is not None and prev_sig != acct_sig:
            # Broker account/server switched inside the terminal: reset live subscription cache & stale live files.
            self._sub_state.pop(bridge_dir, None)
            for stale_name in ("live_sub.json", "live_ticks.json", "live_ticks.bin"):
                with contextlib.suppress(OSError):
                    (bridge_dir / stale_name).unlink(missing_ok=True)
        self._last_account[bridge_dir] = acct_sig
        pid = self._find_pid(path) if need_pid else None
        return layout, bridge_dir, hb, pid

    def _refresh_live_subscription(
        self, bridge_dir: Path, symbols: list[str], *, hb: HeartbeatSnapshot | None = None
    ) -> int:
        now_ms = self._now_ms()
        st = self._sub_state.get(bridge_dir)
        if st is None or st["symbols"] != symbols or (now_ms - int(st["writtenAtMs"])) >= LIVE_SUB_TTL_MS:
            self._live_seq += 1
            seq = self._live_seq
            needs_write = True
        else:
            seq = int(st["seq"])
            needs_write = (now_ms - int(st["writtenAtMs"])) >= LIVE_SUB_REFRESH_MS
        if needs_write:
            payload: dict[str, Any] = {
                "protocolVersion": BRIDGE_PROTOCOL_VERSION,
                "sessionId": self._session_id,
                "seq": seq,
                "symbols": list(symbols),
                "updatedAtMs": now_ms,
                "ttlMs": LIVE_SUB_TTL_MS,
                "expiresAtMs": now_ms + LIVE_SUB_TTL_MS,
            }
            if hb is not None:
                payload["server"] = hb.server
                payload["login"] = hb.login
            bridge_dir.mkdir(parents=True, exist_ok=True)
            sub_path = bridge_dir / "live_sub.json"
            sub_tmp = bridge_dir / "live_sub.tmp"
            try:
                sub_tmp.write_bytes(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
                os.replace(sub_tmp, sub_path)
            except BaseException:
                sub_tmp.unlink(missing_ok=True)
                raise
            self._sub_state[bridge_dir] = {
                "seq": seq,
                "symbols": list(symbols),
                "writtenAtMs": now_ms,
            }
        return seq

    def _try_read_live_ticks(
        self, bridge_dir: Path, seq: int, symbols: list[str], hb: HeartbeatSnapshot
    ) -> dict[str, Any] | None:
        if not hb.fresh:
            return None
        meta = _read_json_retry(bridge_dir / "live_ticks.json")
        if not meta:
            return None
        if meta.get("sessionId") != self._session_id:
            return None
        if hb.instance_id and meta.get("instanceId") != hb.instance_id:
            return None
        if meta.get("server") != hb.server:
            return None
        try:
            meta_login = int(meta.get("login") or 0)
            int(meta["updatedAtMs"])
            raw_seq = meta.get("seq")
            meta_seq = int(raw_seq) if raw_seq is not None else -1
        except (KeyError, TypeError, ValueError):
            return None
        if meta_login != hb.login:
            return None
        if meta_seq != seq:
            return None
        if meta.get("symbols") != symbols:
            return None
        bin_path = bridge_dir / "live_ticks.bin"
        if not bin_path.is_file():
            return None
        try:
            _kind, arr = read_txb1_file(bin_path, expected_kind=TXB1_KIND_TICKS_QUOTE)
        except MarketError:
            return None
        if len(arr) != len(symbols):
            return None
        present = meta.get("present") or []
        lasts = meta.get("last") or []
        vols = meta.get("volume") or []
        ticks_out: dict[str, Any] = {}
        for idx, sym in enumerate(symbols):
            is_present = bool(present[idx]) if idx < len(present) else (int(arr["time_msc"][idx]) > 0)
            if not is_present:
                ticks_out[sym] = None
            else:
                ticks_out[sym] = {
                    "time_msc": int(arr["time_msc"][idx]),
                    "bid": float(arr["bid"][idx]),
                    "ask": float(arr["ask"][idx]),
                    "last": float(lasts[idx]) if idx < len(lasts) else 0.0,
                    "volume": float(vols[idx]) if idx < len(vols) else 0.0,
                    "flags": int(arr["flags"][idx]),
                }
        connected = bool(meta.get("connected", hb.connected)) and hb.connected
        return {"ticks": ticks_out, "connected": connected}

    async def _send_rpc(
        self,
        bridge_dir: Path,
        op: str,
        payload: dict[str, Any],
        *,
        timeout: float,
        terminal_path: str | None = None,
        initial_hb: HeartbeatSnapshot | None = None,
    ) -> dict[str, Any]:
        req_dir = bridge_dir / "req"
        resp_dir = bridge_dir / "resp"
        req_dir.mkdir(parents=True, exist_ok=True)
        resp_dir.mkdir(parents=True, exist_ok=True)

        req_id = uuid.uuid4().hex[:16]
        prefix = "0_" if op in _LIVE_OPS else "1_"
        req_path = req_dir / f"{prefix}{req_id}.json"
        resp_path = resp_dir / f"{req_id}.json"
        req_tmp = req_dir / f"{prefix}{req_id}.tmp"
        req_bytes = json.dumps({"id": req_id, "op": op, **payload}, separators=(",", ":")).encode("utf-8")
        try:
            req_tmp.write_bytes(req_bytes)
            os.replace(req_tmp, req_path)
        except BaseException:
            req_tmp.unlink(missing_ok=True)
            raise

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        poll_s = 0.002
        last_hb_check = loop.time()
        corrupt_first_seen: float | None = None
        try:
            while True:
                now_mono = loop.time()
                if resp_path.is_file():
                    reply = _read_json_retry(resp_path)
                    if reply is not None:
                        resp_path.unlink(missing_ok=True)
                        return reply
                    if corrupt_first_seen is None:
                        corrupt_first_seen = now_mono
                    elif now_mono - corrupt_first_seen >= 0.5:
                        resp_path.unlink(missing_ok=True)
                        req_path.unlink(missing_ok=True)
                        (resp_dir / f"{req_id}.bin").unlink(missing_ok=True)
                        raise MarketError(
                            "source_unavailable",
                            t("MetaTrader 5 bridge returned a corrupt response"),
                            source_id="mt5",
                            details={"reason": "bridge_corrupt_response"},
                        )
                else:
                    corrupt_first_seen = None
                if now_mono >= deadline:
                    req_path.unlink(missing_ok=True)
                    raise MarketError(
                        "source_unavailable",
                        t("MetaTrader 5 request timed out"),
                        source_id="mt5",
                    )
                if now_mono - last_hb_check >= 1.0:
                    last_hb_check = now_mono
                    cur_hb = _parse_heartbeat(bridge_dir, now_ms=self._now_ms())
                    if cur_hb is None:
                        await asyncio.sleep(0.05)
                        if resp_path.is_file():
                            continue
                        cur_hb = _parse_heartbeat(bridge_dir, now_ms=self._now_ms())
                    offline = False
                    if cur_hb is None:
                        offline = True
                    elif cur_hb.protocol_version != BRIDGE_PROTOCOL_VERSION:
                        offline = True
                    elif (
                        initial_hb is not None
                        and initial_hb.instance_id
                        and cur_hb.instance_id
                        and cur_hb.instance_id != initial_hb.instance_id
                    ):
                        offline = True
                    elif not cur_hb.fresh:
                        pid = await asyncio.to_thread(self._find_pid, terminal_path) if terminal_path else None
                        in_flight = (not req_path.is_file()) or cur_hb.busy
                        if pid is None or not in_flight:
                            offline = True
                    if offline:
                        if resp_path.is_file():
                            continue
                        req_path.unlink(missing_ok=True)
                        raise MarketError(
                            "source_unavailable",
                            t("MetaTrader 5 connection plugin went offline"),
                            source_id="mt5",
                            details={"reason": "bridge_offline"},
                        )
                await asyncio.sleep(min(poll_s, max(0.001, deadline - now_mono)))
                if poll_s < 0.015:
                    poll_s = min(0.015, poll_s * 1.5)
        except asyncio.CancelledError:
            req_path.unlink(missing_ok=True)
            resp_path.unlink(missing_ok=True)
            (resp_dir / f"{req_id}.bin").unlink(missing_ok=True)
            raise

    @staticmethod
    def _decode_binary_reply(
        resp_dir: Path,
        op: str,
        reply: dict[str, Any],
        *,
        out_dir: str | None = None,
    ) -> dict[str, Any]:
        raw_bin_name = reply.get("binFile")
        bin_path: Path | None = None
        if raw_bin_name is not None:
            bin_name = str(raw_bin_name)
            if (
                not bin_name
                or Path(bin_name).name != bin_name
                or "/" in bin_name
                or "\\" in bin_name
                or ".." in bin_name
            ):
                raise MarketError(
                    "source_unavailable",
                    t("MetaTrader 5 bridge returned an invalid binary file reference"),
                    source_id="mt5",
                    details={"reason": "bridge_invalid_bin_file"},
                )
            bin_path = resp_dir / bin_name
        try:
            if op in ("rates_range", "rates_last"):
                if bin_path is None:
                    arr = np.empty(0, dtype=RATES_DTYPE)
                else:
                    _kind, arr = read_txb1_file(bin_path, expected_kind=TXB1_KIND_RATES)
                rows = [
                    [
                        int(r["time_sec"]),
                        float(r["open"]),
                        float(r["high"]),
                        float(r["low"]),
                        float(r["close"]),
                        float(r["tick_volume"]),
                        float(r["real_volume"]),
                        int(r["spread"]),
                    ]
                    for r in arr
                ]
                out: dict[str, Any] = {"rows": rows, "point": float(reply.get("point") or 0.0)}
                if op == "rates_last":
                    out["connected"] = bool(reply.get("connected", True))
                return out

            if op == "ticks_range":
                if bin_path is None:
                    arr = np.empty(0, dtype=TICKS_QUOTE_DTYPE)
                else:
                    _kind, arr = read_txb1_file(bin_path, expected_kind=TXB1_KIND_TICKS_QUOTE)
                if len(arr) == 0:
                    if out_dir:
                        return {"parquetPath": None, "rows": 0}
                    return {"time_msc": [], "bid": [], "ask": [], "flags": []}
                if out_dir:
                    return _write_ticks_parquet(
                        out_dir,
                        "mt5_ticks",
                        {
                            "time_msc": arr["time_msc"].astype("int64"),
                            "bid": arr["bid"].astype("float64"),
                            "ask": arr["ask"].astype("float64"),
                            "flags": arr["flags"].astype("int32"),
                        },
                    )
                return {
                    "time_msc": arr["time_msc"].astype("int64").tolist(),
                    "bid": arr["bid"].astype("float64").tolist(),
                    "ask": arr["ask"].astype("float64").tolist(),
                    "flags": arr["flags"].astype("int32").tolist(),
                }

            if op == "trades_range":
                if bin_path is None:
                    arr = np.empty(0, dtype=TICKS_TRADE_DTYPE)
                else:
                    _kind, arr = read_txb1_file(bin_path, expected_kind=TXB1_KIND_TICKS_TRADE)
                if len(arr) == 0:
                    if out_dir:
                        return {"parquetPath": None, "rows": 0}
                    return {"time_msc": [], "last": [], "volume": [], "flags": []}
                if out_dir:
                    return _write_ticks_parquet(
                        out_dir,
                        "mt5_trades",
                        {
                            "time_msc": arr["time_msc"].astype("int64"),
                            "last": arr["last"].astype("float64"),
                            "volume": arr["volume"].astype("float64"),
                            "flags": arr["flags"].astype("int32"),
                        },
                    )
                return {
                    "time_msc": arr["time_msc"].astype("int64").tolist(),
                    "last": arr["last"].astype("float64").tolist(),
                    "volume": arr["volume"].astype("float64").tolist(),
                    "flags": arr["flags"].astype("int32").tolist(),
                }

            if op == "ticks_from":
                if bin_path is None:
                    return {
                        "time_msc": [],
                        "last": [],
                        "volume": [],
                        "flags": [],
                        "connected": bool(reply.get("connected", True)),
                    }
                kind, arr = read_txb1_file(bin_path)
                if kind == TXB1_KIND_TICKS_QUOTE:
                    return {
                        "time_msc": arr["time_msc"].astype("int64").tolist(),
                        "bid": arr["bid"].astype("float64").tolist(),
                        "ask": arr["ask"].astype("float64").tolist(),
                        "flags": arr["flags"].astype("int32").tolist(),
                        "connected": bool(reply.get("connected", True)),
                    }
                if kind == TXB1_KIND_TICKS_TRADE:
                    return {
                        "time_msc": arr["time_msc"].astype("int64").tolist(),
                        "last": arr["last"].astype("float64").tolist(),
                        "volume": arr["volume"].astype("float64").tolist(),
                        "flags": arr["flags"].astype("int32").tolist(),
                        "connected": bool(reply.get("connected", True)),
                    }
                raise MarketError(
                    "source_unavailable",
                    t("MetaTrader 5 bridge payload kind mismatch (got {got}, expected {expected})", got=kind, expected=TXB1_KIND_TICKS_TRADE),
                    source_id="mt5",
                )

            if op == "ticks_last":
                symbols = list(reply.get("symbols") or ())
                if bin_path is None:
                    arr = np.empty(0, dtype=TICKS_QUOTE_DTYPE)
                else:
                    _kind, arr = read_txb1_file(bin_path, expected_kind=TXB1_KIND_TICKS_QUOTE)
                present = reply.get("present") or []
                lasts = reply.get("last") or []
                vols = reply.get("volume") or []
                ticks_out: dict[str, Any] = {}
                for idx, sym in enumerate(symbols):
                    if idx >= len(arr):
                        ticks_out[sym] = None
                        continue
                    is_present = bool(present[idx]) if idx < len(present) else (int(arr["time_msc"][idx]) > 0)
                    if not is_present:
                        ticks_out[sym] = None
                    else:
                        ticks_out[sym] = {
                            "time_msc": int(arr["time_msc"][idx]),
                            "bid": float(arr["bid"][idx]),
                            "ask": float(arr["ask"][idx]),
                            "last": float(lasts[idx]) if idx < len(lasts) else 0.0,
                            "volume": float(vols[idx]) if idx < len(vols) else 0.0,
                            "flags": int(arr["flags"][idx]),
                        }
                return {"ticks": ticks_out, "connected": bool(reply.get("connected", True))}

            raise MarketError("invalid_input", t("Unknown operation {op}", op=op), source_id="mt5")
        finally:
            if bin_path is not None:
                bin_path.unlink(missing_ok=True)

    async def call(self, op: str, *, timeout: float | None = None, **params: Any) -> dict[str, Any]:
        eff_timeout = (
            float(timeout)
            if timeout is not None
            else (min(15.0, self._default_timeout) if op == "ticks_last" else self._default_timeout)
        )
        path = str(params.get("path") or "")
        _layout, bridge_dir, hb, pid = await asyncio.to_thread(
            self._require_online_bridge, path, need_pid=(op in ("connect", "symbols"))
        )

        if op == "ticks_last":
            raw_symbols = params.get("symbols")
            symbols: list[str] = [str(sym) for sym in raw_symbols] if raw_symbols else []
            if not hb.connected:
                return {"ticks": {}, "connected": False}
            seq = await asyncio.to_thread(self._refresh_live_subscription, bridge_dir, symbols, hb=hb)
            fast = await asyncio.to_thread(self._try_read_live_ticks, bridge_dir, seq, symbols, hb)
            if fast is not None:
                return fast

        out_dir = params.get("out_dir")
        rpc_params = {k: v for k, v in params.items() if k not in ("path", "out_dir")}
        reply = await self._send_rpc(
            bridge_dir,
            op,
            rpc_params,
            timeout=eff_timeout,
            terminal_path=path,
            initial_hb=hb,
        )
        if not reply.get("ok"):
            code = str(reply.get("code") or "source_unavailable")
            raw_msg = reply.get("message")
            if code == "local_program_off":
                raise _off_error(raw_msg)
            msg = _translate_worker_message(raw_msg) if raw_msg else t("MetaTrader 5 request failed")
            raise MarketError(code, msg, source_id="mt5")

        if op in ("connect", "symbols"):
            result = dict(reply.get("result") or {})
            result.setdefault("pid", pid)
            return result

        return await asyncio.to_thread(
            self._decode_binary_reply,
            bridge_dir / "resp",
            op,
            reply,
            out_dir=out_dir,
        )

    async def close(self) -> None:
        for bridge_dir in list(self._sub_state):
            with contextlib.suppress(OSError):
                (bridge_dir / "live_sub.json").unlink(missing_ok=True)
        self._sub_state.clear()
        self._last_account.clear()
        self._layout_cache.clear()
