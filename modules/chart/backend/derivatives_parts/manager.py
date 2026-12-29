"""Native derivatives indicator manager dispatching to per-indicator classes."""
from __future__ import annotations

from ..feeds import Feed, ProjectedFeed
from .base import BaseDerivativeInstance
from .funding_rate import FundingRateInstance
from .liquidation_flow import LiquidationFlowInstance
from .liquidation_heatmap import LiquidationHeatmapInstance
from .native_base import NativeIndicatorManagerBase
from .open_interest import OpenInterestInstance
from .realized_liquidations import RealizedLiquidationsInstance

_INSTANCE_CLASSES: dict[str, type[BaseDerivativeInstance]] = {
    "open_interest": OpenInterestInstance,
    "funding_rate": FundingRateInstance,
    "liquidation_flow": LiquidationFlowInstance,
    "realized_liquidations": RealizedLiquidationsInstance,
    "liquidation_heatmap": LiquidationHeatmapInstance,
}


class NativeDerivativesManager(NativeIndicatorManagerBase[BaseDerivativeInstance]):
    """Shared registry of active native derivatives instances per feed + indicator + params."""

    def _create_instance(
        self,
        key: tuple,
        feed: Feed | ProjectedFeed,
        ref: dict,
        params: dict,
    ) -> BaseDerivativeInstance:
        ind_id = ref["id"]
        cls = _INSTANCE_CLASSES[ind_id]
        return cls(self, key, feed, ind_id, params)
