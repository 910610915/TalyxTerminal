"""Default domain adapters registered into ``AdapterRegistry``.

Wave 2 workers modify ONLY their respective adapter module:
- ``adapters/strategy.py``   -> B2a
- ``adapters/signal.py``     -> B2b
- ``adapters/allocation.py`` -> B2b
- ``adapters/notebook.py``   -> B2c
"""
from __future__ import annotations

from ..domain_registry import AdapterRegistry
from .allocation import AllocationAdapter
from .notebook import NotebookAdapter
from .signal import SignalAdapter
from .strategy import StrategyAdapter


def register_default_adapters(registry: AdapterRegistry) -> AdapterRegistry:
    registry.register(SignalAdapter())
    registry.register(AllocationAdapter())
    registry.register(StrategyAdapter())
    registry.register(NotebookAdapter())
    return registry
