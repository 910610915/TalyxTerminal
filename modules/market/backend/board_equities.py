"""Compatibility re-export shim for ``board_equities`` (implementations live under ``board_services``)."""

from __future__ import annotations

from .board_services.equities_cn import _CN_CSI300_FALLBACK, CnEquitiesService
from .board_services.equities_cn_flow import CnFlowService, _dedupe_lhb_rows
from .board_services.equities_hk import _HK_CORE_FALLBACK, HkEquitiesService
from .board_services.equities_us import UsEquitiesService, _build_us_sp500_map_groups
from .board_services.overview import BoardOverviewService

__all__ = [
    "BoardOverviewService",
    "CnEquitiesService",
    "CnFlowService",
    "HkEquitiesService",
    "UsEquitiesService",
    "_CN_CSI300_FALLBACK",
    "_HK_CORE_FALLBACK",
    "_build_us_sp500_map_groups",
    "_dedupe_lhb_rows",
]
