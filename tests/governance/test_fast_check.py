"""Verify fast_check target mapping for manifests, AI docs, split declarations, and Rust crates."""

from pathlib import Path

from scripts.checks.fast_check import (
    ROOT,
    map_python_tests,
    map_rust_crates,
    map_vitest_targets,
    matches_module,
    needs_contract_check,
    needs_manifest_tests,
)


def test_fast_check_maps_manifest_and_ai_docs_to_governance_tests():
    assert needs_manifest_tests(["modules/quant/GUIDE.md"])
    assert needs_manifest_tests(["modules/quant/docs/strategy.md"])
    assert needs_manifest_tests(["modules/quant/talyx.module.json"])

    mapped = map_python_tests(["modules/quant/GUIDE.md"])
    assert "tests/governance/test_manifests.py" in mapped
    assert "tests/governance/test_ai_declarations.py" in mapped


def test_fast_check_detects_split_declaration_files_for_contract_check():
    assert needs_contract_check(["modules/quant/backend/public_inputs.py"])
    assert needs_contract_check(["modules/market/backend/public_actions.py"])
    assert needs_contract_check(["host/platform/declarations.py"])
    assert not needs_contract_check(["docs/development.md"])


def test_fast_check_maps_rust_crates_and_module_filter():
    crates = map_rust_crates(["crates/talyx_quant_engine/src/rules.rs"])
    assert crates == [ROOT / "crates" / "talyx_quant_engine" / "Cargo.toml"]
    assert matches_module("crates/talyx_quant_engine/src/rules.rs", "quant")
    assert not matches_module("crates/talyx_quant_engine/src/rules.rs", "market")
    assert map_rust_crates(["modules/quant/backend/entry.py"], root=Path(ROOT)) == []


def test_fast_check_maps_desktop_files_to_platform_and_skips_vitest():
    assert matches_module("desktop/src/main.ts", "platform")
    py_targets = map_python_tests(["desktop/src/main.ts"])
    assert "tests/platform/test_desktop.py" in py_targets
    assert "tests/unit/platform/test_desktop_lifecycle.py" in py_targets
    assert "tests/unit/platform/test_desktop_channel.py" in py_targets
    assert map_vitest_targets(["desktop/src/main.ts", "desktop/src/desktop.test.ts"]) == []
