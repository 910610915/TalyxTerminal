"""Pydantic models for Quant's 7 public events and 1 trigger stream (`research_facts`)."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict


class Empty(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Event(BaseModel):
    model_config = ConfigDict(extra="allow")


class ResearchCompletedEvent(_Event):
    runId: str
    objectId: str
    state: Literal["completed", "failed", "cancelled", "interrupted"]


class ObjectChangedEvent(_Event):
    objectId: str
    kind: Literal["signal", "allocation", "strategy", "notebook", "folder"]
    workspaceId: str
    version: int = 0


class ObjectRunChangedEvent(_Event):
    runId: str
    objectId: str
    workspaceId: str
    state: str


class LibraryChangedEvent(_Event):
    itemId: str
    name: str
    kind: Literal["signal", "strategy_returns", "allocation"]
    action: Literal["published", "deleted", "refs_switched"]
    versionId: str | None = None
    version: int | None = None


class PackagesChangedEvent(_Event):
    state: Literal["completed", "failed", "cancelled"]
    mode: Literal["host", "overlay"]
    packages: list[str] = []


class OptionalPackagesChangedEvent(_Event):
    package: Literal["xgboost", "catboost"]
    status: Literal["not_installed", "installing", "installed", "user_overlay"]
    source: Literal["ml_extras", "user_overlay", "environment", "missing"]


class ResearchListsChangedEvent(_Event):
    listId: str


class ResearchFactsCursor(_Event):
    cursor: str | None = None


class ResearchFact(_Event):
    eventId: str
    workspaceId: str
    type: str
    occurredAt: str
    observedAt: str
    object: dict[str, Any]
    payload: dict[str, Any]
    correlationId: str | None = None
