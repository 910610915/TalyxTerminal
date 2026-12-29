"""Platform Community Discover extension point and user-only catalog/detail/import actions."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field
from talyx_sdk.declare import Model

from .. import services as s
from ._common import module
from .workspaces import PanelTarget

CommunityDomainCode = Literal["universal", "us", "cn", "hktw", "crypto", "fx"]


class CommunityContentDescriptor(Model):
    category: Annotated[str, Field(min_length=1, max_length=64)]
    label: Annotated[str, Field(min_length=1, max_length=120)]
    scope: Literal["global", "workspace"]
    hasImage: bool = True
    importAction: Annotated[str, Field(min_length=3, max_length=120)]
    checkConflictAction: Annotated[str, Field(min_length=3, max_length=120)] | None = None
    primaryLabel: Annotated[str, Field(min_length=1, max_length=120)] | None = None
    openInWorkspaceLabel: Annotated[str, Field(min_length=1, max_length=120)] | None = None
    order: int = 100


module.extension_point(
    "community_content",
    description="A discoverable content category that a module can import from the TALYX Community catalog.",
    descriptor=CommunityContentDescriptor,
)


class CommunityAuthor(Model):
    name: str
    github: str


class CommunityLocaleText(Model):
    title: str
    summary: str


class CommunityCategory(Model):
    category: str
    module: str
    label: str
    scope: Literal["global", "workspace"]
    hasImage: bool
    importAction: str
    checkConflictAction: str | None = None
    primaryLabel: str | None = None
    openInWorkspaceLabel: str | None = None
    order: int = 100


class CommunityCatalogItem(Model):
    id: str
    module: str
    category: str
    official: bool
    featured: int | None = None
    version: str
    license: str
    minPlatformVersion: str
    author: CommunityAuthor
    domains: list[CommunityDomainCode]
    tags: list[str]
    updatedAt: str
    defaultLocale: str
    locales: dict[str, CommunityLocaleText]
    itemCommit: str
    ruleSnippet: str | None = None
    compatible: bool
    previewUrl: str | None = None
    previewLightUrl: str | None = None
    detailCached: bool


class CommunityCatalogInput(Model):
    refresh: bool = False


class CommunityCatalogOutput(Model):
    status: Literal["online", "cached", "offline_empty"]
    platformVersion: str
    fetchedAt: str | None = None
    staleReason: str | None = None
    categories: list[CommunityCategory]
    items: list[CommunityCatalogItem]


class CommunityDetailInput(Model):
    itemId: Annotated[str, Field(min_length=2, max_length=64)]
    locale: Annotated[str, Field(min_length=1, max_length=32)] | None = None
    refresh: bool = False


class CommunityMethodology(Model):
    universe: str
    period: str
    timeframe: str
    costs: str
    source: str


class CommunityParam(Model):
    name: str
    default: str
    description: str


class CommunitySourceFile(Model):
    path: str
    content: str
    size: int


class CommunityDetailOutput(Model):
    itemId: str
    itemCommit: str
    cached: bool
    staleReason: str | None = None
    dataRequirements: str
    extraPackages: list[str]
    methodology: CommunityMethodology | None = None
    params: list[CommunityParam] | None = None
    readmeMarkdown: str
    files: list[CommunitySourceFile]


class CommunityCheckConflictInput(Model):
    itemId: Annotated[str, Field(min_length=2, max_length=64)]


class CommunityCheckConflictOutput(Model):
    hasConflict: bool
    existingName: str | None = None
    hasUnsavedEdits: bool = False
    message: str | None = None


class CommunityConflict(Model):
    existingName: str
    hasUnsavedEdits: bool = False
    message: str


class CommunityNotice(Model):
    message: str
    actionLabel: str | None = None
    actionTarget: PanelTarget | None = None


class CommunityImportInput(Model):
    itemId: Annotated[str, Field(min_length=2, max_length=64)]
    workspaceId: Annotated[str, Field(min_length=1, max_length=120)] | None = None
    conflictResolution: Literal["ask", "overwrite", "copy"] = "ask"
    openInWorkspace: bool = False


class CommunityImportOutput(Model):
    status: Literal["imported", "conflict"]
    conflict: CommunityConflict | None = None
    importedName: str | None = None
    openTarget: PanelTarget | None = None
    missingPackages: list[str] = Field(default_factory=list)
    notice: CommunityNotice | None = None


@module.action("community.catalog", effects=["read", "external"], callers=["user"])
async def community_catalog(input: CommunityCatalogInput, call) -> CommunityCatalogOutput:
    """Fetch the Community Discover catalog index and installed content categories (with ETag and offline cache)."""
    return await s.HOST.community.catalog(refresh=input.refresh)


@module.action("community.detail", effects=["read", "external"], callers=["user"])
async def community_detail(input: CommunityDetailInput, call) -> CommunityDetailOutput:
    """Read and SHA-256-verify a community item's metadata, README, and source files (supports offline cached reads)."""
    return await s.HOST.community.detail(input.itemId, locale=input.locale, refresh=input.refresh)


@module.action("community.check_conflict", effects=["read", "external"], callers=["user"])
async def community_check_conflict(input: CommunityCheckConflictInput, call) -> CommunityCheckConflictOutput:
    """Check whether importing a community item would conflict with an existing local item or unsaved editor buffer."""
    return await s.HOST.community.check_conflict(input.itemId, call.caller)


@module.action("community.import", effects=["write", "external"], callers=["user"])
async def community_import(input: CommunityImportInput, call) -> CommunityImportOutput:
    """Import a verified community item into the declaring module (globally or into an open workspace)."""
    return await s.HOST.community.import_item(
        input.itemId,
        call.caller,
        workspace_id=input.workspaceId,
        conflict_resolution=input.conflictResolution,
        open_in_workspace=input.openInWorkspace,
    )
