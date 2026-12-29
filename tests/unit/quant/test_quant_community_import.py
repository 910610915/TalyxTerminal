"""Unit tests for Quant community import: blacklist enforcement, multi-file ObjectStore writes, and extraPackages notice."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from talyx_sdk import ContractError

from modules.quant.backend.adapters.allocation import AllocationAdapter
from modules.quant.backend.adapters.notebook import NotebookAdapter
from modules.quant.backend.adapters.signal import SignalAdapter
from modules.quant.backend.adapters.strategy import StrategyAdapter
from modules.quant.backend.community_import import import_community
from modules.quant.backend.domain_registry import AdapterRegistry
from modules.quant.backend.ml_extras import MlExtrasManager
from modules.quant.backend.object_store import ObjectStore
from modules.quant.backend.public_inputs import CommunityImportInput
from modules.quant.backend.public_results import CommunityImportResult
from modules.quant.backend.work_records import WorkRecords


def _import_via_contract(ctx, services, raw_input: dict[str, Any]) -> dict[str, Any]:
    validated_in = CommunityImportInput.model_validate(raw_input).model_dump(mode="json")
    raw_out = asyncio.run(import_community(ctx, services, validated_in))
    return CommunityImportResult.model_validate(raw_out).model_dump(mode="json")


class _FakeQuantCtx:
    def __init__(self, ws_id: str | None = "ws-1") -> None:
        self._ws = ws_id
        self.published: list[tuple[str, dict[str, Any]]] = []

    def workspace(self) -> str | None:
        return self._ws

    def publish(self, event: str, payload: dict[str, Any]) -> None:
        self.published.append((event, payload))


def _make_services(tmp_path: Path, *, installed_overlay: list[str] | None = None):
    ctx = _FakeQuantCtx("ws-1")
    records = WorkRecords(tmp_path / "quant-data")
    registry = AdapterRegistry()
    registry.register(SignalAdapter())
    registry.register(AllocationAdapter())
    registry.register(StrategyAdapter())
    registry.register(NotebookAdapter())
    store = ObjectStore(ctx, records, registry, library=None)
    ml_extras = MlExtrasManager(ctx, tmp_path / "quant-data", env_checker=lambda _name: False)
    packages = SimpleNamespace(status=lambda: {"installed": list(installed_overlay or [])})
    services = SimpleNamespace(store=store, ml_extras=ml_extras, packages=packages)
    return ctx, services, records


def test_quant_rejects_notebook_and_every_private_reference_blacklist_item(tmp_path: Path) -> None:
    ctx, services, records = _make_services(tmp_path)
    try:
        # 1. Explicit notebook rejection
        with pytest.raises(ContractError) as exc:
            _import_via_contract(ctx, services, {
                "itemId": "nb-1",
                "category": "notebook",
                "title": "My Notebook",
                "payload": {},
                "files": {},
            })
        assert exc.value.code == "invalid_input"

        with pytest.raises(ContractError) as exc:
            _import_via_contract(ctx, services, {
                "itemId": "nb-2",
                "category": "strategy",
                "title": "Sneaky Notebook",
                "payload": {"kind": "notebook"},
                "files": {},
            })
        assert exc.value.code == "invalid_input"

        # 2. Exhaustive private reference blacklist (including signal_settings / strategy_settings & nested strings)
        blacklisted_cases: list[tuple[str, dict[str, Any]]] = [
            ("strategy", {"fromRun": {"runId": "r1"}}),
            ("strategy", {"fromVersion": "v1"}),
            ("strategy", {"fromNotebook": {"objectId": "not_1"}}),
            ("strategy", {"copyOf": "str_1"}),
            ("signal", {"libraryInputs": {"x": "v1"}}),
            ("strategy", {"data": {"list": "lst_1"}}),
            ("strategy", {"data": {"listId": "lst_1"}}),
            ("strategy", {"data": {"freezeId": "frz_1"}}),
            ("strategy", {"data": {"importId": "imp_1"}}),
            ("strategy", {"data": {"derivedSeries": ["ds1"]}}),
            ("strategy", {"data": {"source": "private_src"}}),
            ("strategy", {"data": {"universe": "code", "candidates": {"list": "lst_1"}}}),
            ("strategy", {"data": {"universe": "code", "candidates": {"listId": "lst_1"}}}),
            ("strategy", {"data": {"universe": "code", "candidates": {"freezeId": "frz_1"}}}),
            ("allocation", {"params": {"pool": [{"strategyObjectId": "str_123"}]}}),
            ("allocation", {"params": {"pool": [{"versionId": "ver_123"}]}}),
            ("signal", {"params": {"inputs": [{"versionId": "ver_123"}]}}),
            ("strategy", {"params": {"signal": {"versionId": "ver_123"}}}),
            ("strategy", {"params": {"allocation": {"versionId": "ver_123"}}}),
            ("signal", {"mode": "formula", "formula": "CSRank($lib.alpha)"}),
            ("signal", {"mode": "tabular_ml", "params": {"featureSet": "library"}}),
            ("signal", {"mode": "tabular_ml", "params": {"customFormulas": {"f1": "CSRank($lib.secret)"}}}),
            ("signal", {"mode": "tabular_ml", "params": {"labelFormula": "$lib.target_ret"}}),
            ("strategy", {"run": {"benchmark": {"kind": "symbol", "symbol": "mt5:Demo-Server:EURUSD"}}}),
            ("strategy", {"data": {"symbols": ["mt5:Demo-Server:EURUSD"]}}),
            ("strategy", {"data": {"index": {"symbol": "local:PRIVATE_IDX"}}}),
            ("signal", {"mode": "tabular_ml", "params": {"hyperparams": {"nested": {"expr": "$lib.leak"}}}}),
            ("allocation", {"params": {"pool": [{"instrumentId": "mt5:Live01:XAUUSD"}]}}),
        ]
        for category, bad_payload in blacklisted_cases:
            with pytest.raises(ContractError) as exc:
                _import_via_contract(ctx, services, {
                    "itemId": "bad-item",
                    "category": category,
                    "title": "Bad",
                    "payload": bad_payload,
                    "files": {"strategy.py": "x = 1\n"} if category == "strategy" else {},
                })
            assert exc.value.code == "invalid_input", (category, bad_payload)

        # Path traversal in files rejected
        with pytest.raises(ContractError) as exc:
            _import_via_contract(ctx, services, {
                "itemId": "bad-path",
                "category": "strategy",
                "title": "Bad Path",
                "payload": {},
                "files": {"../escape.py": "x = 1\n"},
            })
        assert exc.value.code == "invalid_input"

        # Nothing written to store
        assert services.store.list(workspace_id="ws-1") == []
    finally:
        records.close()


def test_quant_multifile_import_and_missing_extra_packages_notice(tmp_path: Path) -> None:
    ctx, services, records = _make_services(tmp_path)
    try:
        strategy_code = (
            "from helper import THRESHOLD\n\n"
            "class CommunityTrend:\n"
            "    def on_bar(self, ctx):\n"
            "        _ = THRESHOLD\n"
        )
        helper_code = "THRESHOLD = 0.02\n"
        res = _import_via_contract(ctx, services, {
            "itemId": "trend-multi",
            "category": "strategy",
            "title": "Community Trend Multi",
            "payload": {
                "data": {"symbols": ["US:AAPL", "US:MSFT"], "timeframe": "1d"},
            },
            "files": {
                "strategy.py": strategy_code,
                "helper.py": helper_code,
            },
            "extraPackages": ["xgboost", "definitely-not-installed-pkg>=1.0"],
            "openInWorkspace": True,
        })
        assert res["status"] == "imported"
        assert res["importedName"] == "Community Trend Multi"
        assert res["openTarget"]["module"] == "quant"
        assert res["openTarget"]["panelType"] == "workspace"
        assert res["openTarget"]["objectId"].startswith("object:str_")
        assert "xgboost" in res["missingPackages"]
        assert "definitely-not-installed-pkg>=1.0" in res["missingPackages"]
        assert res["notice"] is not None
        assert res["notice"]["actionTarget"] == {
            "module": "quant",
            "panelType": "workspace",
            "objectId": "packages",
        }

        # Verify all files actually persisted inside ObjectStore's project directory
        obj_id = res["openTarget"]["objectId"].removeprefix("object:")
        obj = services.store.get(obj_id)
        obj_dir = Path(obj["directory"])
        assert (obj_dir / "strategy.py").read_text(encoding="utf-8") == strategy_code
        assert (obj_dir / "helper.py").read_text(encoding="utf-8") == helper_code

        # Signal (formula) and Allocation (public pool) also import cleanly without extra packages
        sig_res = _import_via_contract(ctx, services, {
            "itemId": "mom-20",
            "category": "signal",
            "title": "Momentum 20",
            "payload": {"mode": "formula", "formula": "CSRank($close / Ref($close, 20) - 1)"},
            "files": {},
            "extraPackages": [],
        })
        assert sig_res["status"] == "imported"
        assert sig_res["missingPackages"] == []
        assert sig_res["notice"] is None
    finally:
        records.close()


def test_quant_custom_entry_replaces_default_template_and_enforces_entry_presence(tmp_path: Path) -> None:
    ctx, services, records = _make_services(tmp_path)
    try:
        main_code = "class CustomEntry:\n    def on_bar(self, ctx):\n        pass\n"
        # 1. Custom entry="main.py" writes ONLY main.py + helper.py, leaving ZERO default strategy.py template
        res = _import_via_contract(ctx, services, {
            "itemId": "custom-entry-strat",
            "category": "strategy",
            "title": "Custom Entry Strat",
            "payload": {
                "entry": "main.py",
                "data": {"symbols": ["US:SPY"], "timeframe": "1d"},
            },
            "files": {
                "main.py": main_code,
                "helper.py": "K = 1\n",
            },
        })
        obj_id = res["openTarget"]["objectId"].removeprefix("object:")
        obj = services.store.get(obj_id)
        obj_dir = Path(obj["directory"])
        assert obj["entry"] == "main.py"
        assert sorted(p.name for p in obj_dir.iterdir()) == ["helper.py", "main.py"]
        assert not (obj_dir / "strategy.py").exists()

        # 2. Custom entry on code-mode signal leaves ZERO default signal.py template
        sig_code = "def compute(data):\n    return data.close\n"
        sig_res = _import_via_contract(ctx, services, {
            "itemId": "custom-code-sig",
            "category": "signal",
            "title": "Custom Code Signal",
            "payload": {"mode": "code", "entry": "alpha.py"},
            "files": {"alpha.py": sig_code},
        })
        sig_obj = services.store.get(sig_res["openTarget"]["objectId"].removeprefix("object:"))
        sig_dir = Path(sig_obj["directory"])
        assert sig_obj["entry"] == "alpha.py"
        assert sorted(p.name for p in sig_dir.iterdir()) == ["alpha.py"]
        assert not (sig_dir / "signal.py").exists()

        # 3. Omitting entry when file is NOT the default entry name MUST raise invalid_input (never fall back to MA Cross)
        for category, payload, files in (
            ("strategy", {"data": {"symbols": ["US:SPY"]}}, {"main.py": main_code}),
            ("strategy", {"data": {"symbols": ["US:SPY"]}}, {}),
            ("signal", {"mode": "code"}, {"other.py": sig_code}),
            ("signal", {"mode": "code"}, {}),
            ("allocation", {"mode": "code"}, {"weights_custom.py": "def weights(r, p, ctx=None): return p\n"}),
            ("allocation", {"mode": "code"}, {}),
        ):
            with pytest.raises(ContractError) as exc:
                _import_via_contract(ctx, services, {
                    "itemId": "missing-entry",
                    "category": category,
                    "title": "Missing Entry",
                    "payload": payload,
                    "files": files,
                })
            assert exc.value.code == "invalid_input", (category, payload, files)
    finally:
        records.close()
