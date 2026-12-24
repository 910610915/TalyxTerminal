"""Strictly lazy loader and ABI/source-hash validator for the Rust strategy engine (``_talyx_quant_engine``).

IMPORTANT: Never import ``_talyx_quant_engine`` at package import time (``strategy_engine/__init__.py``)
so the Quant backend main process stays completely decoupled from the native ``.pyd`` binary.
"""
from __future__ import annotations

import hashlib
import importlib
import sys
from pathlib import Path
from typing import Any

EXPECTED_ABI_VERSION: int = 2

_CACHED_MODULE: Any = None


def _crate_root() -> Path | None:
    """Locate ``crates/talyx_quant_engine`` when running inside a source checkout."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        cand = parent / "crates" / "talyx_quant_engine"
        if (cand / "Cargo.toml").is_file() and (cand / "src").is_dir():
            return cand
    return None


def compute_local_source_hash(crate_dir: Path | None = None) -> str | None:
    """Compute the exact LF-normalized SHA-256 hash emitted by ``crates/talyx_quant_engine/build.rs``."""
    root = crate_dir or _crate_root()
    if root is None or not (root / "Cargo.toml").is_file():
        return None
    rels: list[tuple[str, Path]] = []
    src_dir = root / "src"
    if src_dir.is_dir():
        for p in src_dir.rglob("*.rs"):
            if p.is_file():
                rel = p.relative_to(root).as_posix()
                rels.append((rel, p))
    for name in ("build.rs", "Cargo.toml", "Cargo.lock"):
        cand = root / name
        if cand.is_file():
            rels.append((name, cand))
    rels.sort(key=lambda item: item[0])

    h = hashlib.sha256()
    for rel, path in rels:
        h.update(rel.encode("utf-8"))
        h.update(b"\n")
        raw = path.read_bytes()
        h.update(raw.replace(b"\r", b""))
        h.update(b"\n")
    return h.hexdigest()


def is_rust_engine_loaded() -> bool:
    """Return True if ``_talyx_quant_engine`` has already been imported in this process."""
    if _CACHED_MODULE is not None:
        return True
    mod_name = f"{__package__}._talyx_quant_engine" if __package__ else "_talyx_quant_engine"
    return mod_name in sys.modules or "_talyx_quant_engine" in sys.modules


def load_rust_engine(*, verify_source_hash: bool = True) -> Any:
    """Lazily import ``_talyx_quant_engine`` and validate ABI version & local source freshness."""
    global _CACHED_MODULE
    if _CACHED_MODULE is not None:
        return _CACHED_MODULE

    if __package__:
        mod = importlib.import_module("._talyx_quant_engine", package=__package__)
    else:
        mod = importlib.import_module("_talyx_quant_engine")

    abi = int(mod.abi_version())
    if abi != EXPECTED_ABI_VERSION:
        raise RuntimeError(
            f"Quant Rust engine ABI mismatch: binary has abi_version={abi}, "
            f"Python wrapper expects {EXPECTED_ABI_VERSION}. Rebuild crates/talyx_quant_engine."
        )

    if verify_source_hash:
        expected_hash = compute_local_source_hash()
        if expected_hash is not None:
            actual_hash = str(mod.source_hash())
            if actual_hash != expected_hash:
                raise RuntimeError(
                    "Quant Rust engine binary is stale relative to crates/talyx_quant_engine source "
                    f"(binary={actual_hash[:12]}, source={expected_hash[:12]}). Rebuild the .pyd binary."
                )

    _CACHED_MODULE = mod
    return mod


def engine_build_id() -> str:
    """Return the embedded Rust build identifier (lazily loads ``_talyx_quant_engine``)."""
    return str(load_rust_engine().engine_build_id())


def abi_version() -> int:
    """Return the embedded Rust ABI version (lazily loads ``_talyx_quant_engine``)."""
    return int(load_rust_engine().abi_version())


def source_hash() -> str:
    """Return the embedded Rust source SHA-256 hash (lazily loads ``_talyx_quant_engine``)."""
    return str(load_rust_engine().source_hash())
