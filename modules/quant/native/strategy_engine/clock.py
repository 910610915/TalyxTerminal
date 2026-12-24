"""Rust-driven Strategy Backtest Engine entry point (``ClockEngine``).

All 4-phase OHLC / Magnifier / Tick / Trade event-clock orchestration, matching,
multi-currency accounting, and market rules execute natively inside Rust
(``crates/talyx_quant_engine``) via ``RustClockEngine``. Zero market-name hardcoding
lives in this module.
"""
from __future__ import annotations

from .runtime import RustClockEngine


class ClockEngine(RustClockEngine):
    """Strategy execution engine backed by the Rust ``_talyx_quant_engine`` core."""


__all__ = ["ClockEngine"]
