"""Platform module lifecycle and catalog declarations."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, model_validator
from talyx_sdk.declare import Model

from .. import services as s
from ._common import Empty, Json, module

# ── modules ──────────────────────────────────────────────────────────────────

class ModuleState(Model):
    id: str
    name: str
    version: str
    description: str
    source: Literal["official", "installed"]
    enabled: bool
    state: Literal["starting", "ready", "failed", "stopped"]
    problem: str | None
    pid: int | None = Field(description="Process ID of the connected module interpreter, or null when disconnected.")


class ModuleDefinition(ModuleState):
    manifest: dict[str, Json] = Field(description="talyx.module.json (version 5)")
    contract: dict[str, Json] = Field(description="public/contract.json, generated from the module's code")
    digest: str
    assetBase: str = Field(description="Where the module's files are read (its frontend entry is under it); it "
                           "changes with the digest")


class ModuleId(Model):
    id: str


class InspectSourceInput(Model):
    source: Annotated[str, Field(min_length=1, max_length=1000)] = Field(
        description="Local folder path, local .zip file, GitHub owner/repo, or GitHub release/tag HTTPS URL."
    )


class SourceInspection(Model):
    id: str
    name: str
    version: str
    description: str
    author: str | None = None
    homepage: str | None = None
    repository: str | None = None
    minPlatformVersion: str | None = None
    pythonRequirements: list[str]
    hasContract: bool
    existingVersion: str | None = None
    existingEnabled: bool | None = None
    action: Literal["install", "upgrade", "downgrade", "same"]
    sourceType: Literal["local", "github"]
    sourceKind: Literal["release", "tag"] | None = None
    sourceDisplay: str
    compatible: bool
    warnings: list[str]
    stagingToken: str


class InstallInput(Model):
    path: Annotated[str, Field(min_length=1, max_length=1000)] | None = Field(
        None,
        description="A folder holding talyx.module.json, a zip file of one, or a GitHub owner/repo / URL (with sourceKind='remote').",
    )
    stagingToken: Annotated[str, Field(min_length=1, max_length=120)] | None = Field(
        None,
        description="Token returned by platform.modules.inspect_source.",
    )
    sourceKind: Literal["local", "remote"] = Field(
        "local",
        description="Whether this install reads from local files ('local') or downloads from GitHub ('remote').",
    )

    @model_validator(mode="after")
    def require_one_source(self):
        if bool(self.path) == bool(self.stagingToken):
            raise ValueError("Provide exactly one of path or stagingToken")
        return self


class UpgradeInput(Model):
    path: Annotated[str, Field(min_length=1, max_length=1000)] | None = Field(
        None,
        description="A folder, zip file, or GitHub owner/repo / URL (with sourceKind='remote') containing the new version.",
    )
    stagingToken: Annotated[str, Field(min_length=1, max_length=120)] | None = Field(
        None,
        description="Token returned by platform.modules.inspect_source.",
    )
    sourceKind: Literal["local", "remote"] = Field(
        "local",
        description="Whether this upgrade reads from local files ('local') or downloads from GitHub ('remote').",
    )
    allowDowngrade: bool = Field(
        False,
        description="Must be true to install an older semantic version over a newer installed version.",
    )
    expectedId: Annotated[str, Field(min_length=1, max_length=80)] | None = Field(
        None,
        description="Optional module id guard ensuring the package matches the intended module.",
    )

    @model_validator(mode="after")
    def require_one_source(self):
        if bool(self.path) == bool(self.stagingToken):
            raise ValueError("Provide exactly one of path or stagingToken")
        return self


class ModuleSourceInfo(Model):
    moduleId: str
    sourceType: Literal["local", "github"]
    repo: str | None = None
    sourceKind: Literal["release", "tag"] | None = None
    installedRef: str | None = None
    installedAsset: str | None = None
    latestVersion: str | None = None
    latestTag: str | None = None
    latestCheckedAt: int | None = None
    latestUrl: str | None = None
    latestSourceKind: Literal["release", "tag"] | None = None
    hasUpdate: bool = False


class CheckUpdatesInput(Model):
    moduleId: Annotated[str, Field(min_length=1, max_length=80)] | None = None


class ModuleUpdateStatus(Model):
    moduleId: str
    repo: str
    currentVersion: str
    latestVersion: str | None = None
    latestTag: str | None = None
    latestUrl: str | None = None
    sourceKind: Literal["release", "tag"] | None = None
    hasUpdate: bool
    notModified: bool
    problem: str | None = None


class CheckUpdatesOutput(Model):
    checkedAt: int
    updates: list[ModuleUpdateStatus]
    problem: str | None = None


class ModuleLogsInput(Model):
    id: Annotated[str, Field(min_length=1, max_length=120)]
    tail: Annotated[int, Field(ge=1, le=500)] = 200
    maxChars: Annotated[int, Field(ge=500, le=16000)] = 12000


class ModuleLogEntry(Model):
    seq: int
    ts: str
    text: str


class ModuleLogsOutput(Model):
    moduleId: str
    state: str
    totalLines: int
    truncatedLines: int
    truncatedChars: bool
    lines: list[ModuleLogEntry]


class GenerateContractInput(Model):
    path: Annotated[str, Field(min_length=1, max_length=1000)]


class GenerateContractOutput(Model):
    moduleId: str
    contractPath: str
    actions: int
    streams: int
    events: int


class ThirdPartyTrustState(Model):
    thirdPartyWarningAccepted: bool


@module.action("modules.list", effects=["read"], examples=[{}])
async def modules_list(input: Empty, call) -> list[ModuleState]:
    """Installed modules, whether each is enabled and running, and why one could not start."""
    return s.HOST.modules_list()


class DefinitionsQuery(Model):
    module: str | None = None


@module.action("modules.definitions", effects=["read"], examples=[{}])
async def modules_definitions(input: DefinitionsQuery, call) -> list[ModuleDefinition]:
    """Every installed module's manifest, contract and state, for the window to load module frontends."""
    return [item for item in s.HOST.definitions() if input.module is None or item['id'] == input.module]


@module.action("modules.sources", effects=["read"], examples=[{}])
async def modules_sources(input: Empty, call) -> list[ModuleSourceInfo]:
    """Recorded source and latest-version metadata for installed external modules."""
    return s.HOST.module_sources_list()


@module.action("modules.inspect_source", effects=["read", "external"], callers=["user"])
async def modules_inspect_source(input: InspectSourceInput, call) -> SourceInspection:
    """Inspect a local module folder/zip or GitHub release/tag and stage it safely for confirmation."""
    return await s.HOST.inspect_source(input.source)


@module.action("modules.check_updates", effects=["read", "external"], callers=["user"])
async def modules_check_updates(input: CheckUpdatesInput, call) -> CheckUpdatesOutput:
    """Check GitHub (using ETag) for newer published releases or semantic version tags of external modules."""
    return await s.HOST.check_module_updates(input.moduleId, silent=False)


@module.action("modules.trust_state", effects=["read"], callers=["user"])
async def modules_trust_state(input: Empty, call) -> ThirdPartyTrustState:
    """Whether the user has acknowledged the first-time third-party module security warning."""
    return s.HOST.trust_state()


@module.action("modules.accept_third_party_warning", effects=["write"], callers=["user"])
async def modules_accept_third_party_warning(input: Empty, call) -> ThirdPartyTrustState:
    """Record the user's explicit acknowledgement of the first-time third-party module security notice."""
    return s.HOST.accept_third_party_warning()


@module.action("modules.logs", effects=["read"], callers=["user", "ai"], examples=[{"id": "example", "tail": 100}])
async def modules_logs(input: ModuleLogsInput, call) -> ModuleLogsOutput:
    """Read bounded, secret-redacted runtime and startup logs of a module."""
    return s.HOST.module_logs(input.id, tail=input.tail, max_chars=input.maxChars)


@module.action("modules.generate_contract", effects=["write", "code"], examples=[{"path": "C:/Modules/example"}])
async def modules_generate_contract(input: GenerateContractInput, call) -> GenerateContractOutput:
    """Generate and validate public/contract.json for a module folder inside its own Python environment."""
    return await s.HOST.generate_contract(input.path)


@module.action("modules.enable", effects=["write"], callers=["user", "ai"], examples=[{"id": "example"}])
async def modules_enable(input: ModuleId, call) -> ModuleState:
    """Enable a module and start it."""
    return await s.HOST.enable(input.id)


@module.action("modules.disable", effects=["write"], callers=["user", "ai"], examples=[{"id": "example"}])
async def modules_disable(input: ModuleId, call) -> ModuleState:
    """Stop and disable a module. Refused while another enabled module requires it."""
    return await s.HOST.disable(input.id)


@module.action("modules.reload", effects=["write"], callers=["user", "ai"], examples=[{"id": "example"}])
async def modules_reload(input: ModuleId, call) -> ModuleState:
    """Regenerate a module's contract from its code and restart only that module."""
    return await s.HOST.reload(input.id)


@module.action(
    "modules.install",
    effects={
        "path": "sourceKind",
        "branches": {
            "local": {"effects": ["write", "code"]},
            "remote": {"effects": ["write", "code", "external"]},
        },
    },
    callers=["user", "ai"],
    examples=[{"path": "C:/Modules/example"}, {"path": "owner/repo", "sourceKind": "remote"}],
)
async def modules_install(input: InstallInput, call) -> ModuleState:
    """Install a module from a local folder/zip, GitHub release/tag, or inspected stagingToken, prepare its Python
    environment and missing contract if needed, and start it."""
    return await s.HOST.install(input.path, staging_token=input.stagingToken, source_kind=input.sourceKind)


@module.action(
    "modules.upgrade",
    effects={
        "path": "sourceKind",
        "branches": {
            "local": {"effects": ["write", "code"]},
            "remote": {"effects": ["write", "code", "external"]},
        },
    },
    callers=["user", "ai"],
    examples=[{"path": "C:/Modules/example-v2.zip"}, {"path": "owner/repo", "sourceKind": "remote"}],
)
async def modules_upgrade(input: UpgradeInput, call) -> ModuleState:
    """Atomically upgrade an installed external module in place, preparing its new environment and contract before
    stopping the old version and rolling back automatically if startup fails."""
    return await s.HOST.upgrade(
        input.path,
        staging_token=input.stagingToken,
        source_kind=input.sourceKind,
        allow_downgrade=input.allowDowngrade,
        expected_id=input.expectedId,
    )


@module.action("modules.uninstall", effects=["delete"], callers=["user", "ai"], examples=[{"id": "example"}])
async def modules_uninstall(input: ModuleId, call) -> Empty:
    """Stop and remove an installed module and its environment."""
    await s.HOST.uninstall(input.id)
    return {}


# ── catalog ──────────────────────────────────────────────────────────────────

class PointInput(Model):
    point: str = Field(description="owner.name of an extension point")


class Implementation(Model):
    moduleId: str
    id: str
    descriptor: dict[str, Json]


@module.action("catalog.implementations", effects=["read"], examples=[{"point": "platform.settings_section"}])
async def catalog_implementations(input: PointInput, call) -> list[Implementation]:
    """Implementations of an extension point by enabled modules."""
    return s.HOST.catalog.implementations(input.point)
