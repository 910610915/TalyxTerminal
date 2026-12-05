"""Collaborator modules decomposed from `strategy_base.py` (sizing, rebalance, liquidation, lifecycle)."""
from __future__ import annotations

import importlib
import sys


def import_native(name: str):
    """Import a sibling `native.<name>` module under both `modules.quant.*` and worker `sys.path` layouts."""
    short = f"native.{name}"
    if short in sys.modules:
        return sys.modules[short]
    if __package__ and __package__.startswith("modules.quant"):
        return importlib.import_module(f"..native.{name}", __package__)
    return importlib.import_module(short)
