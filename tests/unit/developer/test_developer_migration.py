"""Unit tests for Developer declarative configuration migration hooks."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from talyx_sdk import ContractError
from talyx_sdk.contract import build
from talyx_sdk.migration import PostImportContext

from modules.developer.backend import entry


class _DummyPlatform:
    async def storage(self) -> dict[str, str]:
        return {}


class _DummyContext:
    module_id = "developer"
    platform = _DummyPlatform()


def test_developer_migration_declaration_and_contract():
    spec = entry.module.migration
    assert spec is not None
    assert spec.replace_paths == ()
    assert spec.preserve_paths == ()
    assert spec.extra_replace_paths == {}
    assert spec.workspace_light_paths == ()
    assert entry.module.format_version == 2

    contract_path = Path(__file__).resolve().parents[3] / "modules/developer/public/contract.json"
    contract = json.loads(contract_path.read_text(encoding="utf-8"))
    built = build(entry.module)
    assert contract["migration"] == built["migration"]
    assert contract["migration"] == {
        "formatVersion": 2,
        "replacePaths": [],
        "preservePaths": [],
    }


def test_developer_migration_export_skips_local_project_paths(tmp_path):
    spec = entry.module.migration
    assert spec is not None
    ctx = _DummyContext()

    inspected = asyncio.run(spec.inspect_export(ctx))
    assert inspected.estimatedBytes == 0
    assert inspected.extras == []
    assert inspected.formatVersion == entry.module.format_version
    assert inspected.summary

    dest = tmp_path / "dev_bundle"
    dest.mkdir()
    meta = asyncio.run(spec.export_bundle(ctx, dest, []))
    assert meta.formatVersion == entry.module.format_version
    assert meta.includedExtras == []
    assert meta.summary
    assert list(dest.iterdir()) == []

    part = asyncio.run(spec.post_import(ctx, PostImportContext()))
    assert part.missingSecrets == []
    assert part.unboundPaths == []
    assert part.pausedItems == []
    assert part.warnings == []


def test_developer_migration_inspect_import_enforces_format_version(tmp_path):
    spec = entry.module.migration
    assert spec is not None
    ctx = _DummyContext()

    same = asyncio.run(spec.inspect_import(ctx, tmp_path, {"formatVersion": 2}))
    assert same.compatible is True
    assert same.willUpgrade is False
    assert same.formatVersion == 2
    assert same.currentFormatVersion == 2

    older = asyncio.run(spec.inspect_import(ctx, tmp_path, {"formatVersion": 1}))
    assert older.compatible is True
    assert older.willUpgrade is True
    assert older.formatVersion == 1
    assert older.currentFormatVersion == 2

    with pytest.raises(ContractError) as exc_info:
        asyncio.run(spec.inspect_import(ctx, tmp_path, {"formatVersion": 3}))
    assert exc_info.value.code == "data_too_new"
