"""Single global RunQueue enforcing the 50% physical RAM budget and CPU concurrency slots.

GPU memory queuing has been removed (Python 3.13 single environment); this queue governs
workspace sweep pools, GBDT multi-threaded training, and Notebook kernels under one memory cap.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import time
from itertools import count

import psutil
from talyx_sdk import ContractError
from talyx_sdk.i18n import t

GB = 1024 ** 3


def physical_memory() -> int:
    return int(psutil.virtual_memory().total)


def available_memory() -> int:
    return int(psutil.virtual_memory().available)


def budget_of(total: int) -> int:
    """Half the machine's RAM while leaving at least 4 GB for the OS/host (floor 1 GB)."""
    return int(min(total * 0.5, max(GB, total - 4 * GB)))


class RunQueue:
    def __init__(self, *, memory: int | None = None, cpus: int | None = None):
        self.total = physical_memory() if memory is None else int(memory)
        self.budget = budget_of(self.total)
        self.cpus = max(1, (os.cpu_count() or 2) // 2) if cpus is None else max(1, int(cpus))
        self.running: dict[str, dict] = {}
        self.waiting: list[dict] = []
        self.changed = asyncio.Condition()
        self.order = count()

    def used(self) -> int:
        return sum(item["memory"] for item in self.running.values())

    def _fits(self, entry: dict) -> bool:
        if self.used() + entry["memory"] > self.budget and self.running:
            return False
        return len(self.running) < self.cpus

    def _next(self, entry: dict) -> bool:
        ready = sorted(self.waiting, key=lambda item: (not item["interactive"], item["order"]))
        for item in ready:
            if self._fits(item):
                return item is entry
        return False

    @contextlib.asynccontextmanager
    async def slot(self, *, owner: str, label: str, interactive: bool, memory: int, on_wait=None):
        """Reserve a slot inside the 50% RAM cap while heavy work executes."""
        if memory > self.budget:
            raise ContractError("unavailable", t("This calculation exceeds the research memory budget."),
                                {"memoryBytes": memory, "budgetBytes": self.budget})
        entry = {
            "owner": owner,
            "label": label,
            "interactive": bool(interactive),
            "memory": int(max(0, memory)),
            "order": next(self.order),
            "since": int(time.time() * 1000),
        }
        async with self.changed:
            self.waiting.append(entry)
            try:
                while not self._next(entry):
                    if on_wait is not None:
                        on_wait(self.position(entry))
                    await self.changed.wait()
            except BaseException:
                self.waiting.remove(entry)
                self.changed.notify_all()
                raise
            self.waiting.remove(entry)
            entry["started"] = int(time.time() * 1000)
            self.running[owner] = entry
            self.changed.notify_all()
        try:
            yield entry
        finally:
            async with self.changed:
                self.running.pop(owner, None)
                self.changed.notify_all()

    def free(self) -> int:
        return int(max(0, min(self.budget - self.used(), available_memory())))

    def position(self, entry: dict) -> int:
        ready = sorted(self.waiting, key=lambda item: (not item["interactive"], item["order"]))
        return ready.index(entry) + 1 if entry in ready else 0
