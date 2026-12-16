"""Allocation private route extension point (Wave 2 B2b).

All legacy allocation held-out, trial, pin-review, and duplicate run routes have been removed.
Standard allocation operations flow through the unified ``object_routes.py`` & 25 public actions.
"""
from __future__ import annotations


def mount_allocations(router, services) -> None:
    """Hook reserved for Wave 2 B2b allocation-specific UI helper routes if needed."""
    return None
