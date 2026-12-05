"""Compatibility re-export shim for ``board_global`` (implementations live under ``board_services``)."""

from __future__ import annotations

from .board_services.events_view import EventsBoardService
from .board_services.global_overview import (
    GlobalBoardService,
    _annualized_volatility_pct,
    _daily_date_text,
)
from .board_services.instrument_detail import InstrumentDetailService

__all__ = [
    "EventsBoardService",
    "GlobalBoardService",
    "InstrumentDetailService",
    "_annualized_volatility_pct",
    "_daily_date_text",
]
