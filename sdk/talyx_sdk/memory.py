"""Garbage collection lifecycle hooks.

Python 3.13 includes incremental generation-2 garbage collection. Disabling automatic full collections and running
stop-the-world ``gc.collect()`` on a timer caused 100-280 ms event-loop stalls during live data streaming, so these
hooks intentionally leave Python's own incremental collector in control.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable


def settle(busy: Callable[[], bool]) -> asyncio.Task | None:
    """Keep Python's standard incremental collector active without periodic stop-the-world pauses."""
    del busy
    return None


def restore(collector: asyncio.Task | None) -> None:
    """Cancel an optional collector task if one was provided."""
    if collector is not None:
        collector.cancel()
