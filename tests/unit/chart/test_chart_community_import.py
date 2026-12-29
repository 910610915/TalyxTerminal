"""Unit tests for Chart community indicator conflict check and safe import (no smoke execution)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from talyx_sdk import ContractError

from modules.chart.backend.community_import import check_community_conflict, import_community
from modules.chart.backend.models import (
    CommunityCheckConflictInput,
    CommunityCheckConflictOutput,
    CommunityImportInput,
    CommunityImportOutput,
)
from modules.chart.backend.pine.indicators import Catalog

VALID_PY = '''"""@pyne"""
from pynecore.lib import close, plot, script, ta

@script.indicator("Demo RSI", overlay=False)
def main():
    plot(ta.rsi(close, 14), "RSI")
'''


class _PoisonEngine:
    """Fails immediately if community import ever attempts to execute smoke()."""

    async def smoke(self, *_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Community import MUST NOT invoke engine.smoke()")


class _PaginatedDeveloperCtx:
    def __init__(self, pages: list[dict[str, Any]]) -> None:
        self.pages = pages
        self.calls: list[dict[str, Any]] = []

    async def call(self, action: str, payload: dict[str, Any]) -> Any:
        assert action == "developer.documents.list"
        self.calls.append(payload)
        cursor = payload.get("cursor")
        idx = int(cursor) if cursor is not None else 0
        return self.pages[idx]


class _FakeChartApp:
    def __init__(self, user_dir: Path, ctx: Any) -> None:
        self.engine = _PoisonEngine()
        self.catalog = Catalog(self.engine, user_dir)  # type: ignore[arg-type]
        self.ctx = ctx
        self.notified = 0

    def notify_indicators_changed(self) -> None:
        self.notified += 1


def _clean_ctx() -> _PaginatedDeveloperCtx:
    return _PaginatedDeveloperCtx([{"documents": [], "nextCursor": None}])


def _check_via_contract(app: _FakeChartApp, raw_input: dict[str, Any]) -> dict[str, Any]:
    validated_in = CommunityCheckConflictInput.model_validate(raw_input).model_dump(mode="json")
    raw_out = asyncio.run(check_community_conflict(app, validated_in))
    return CommunityCheckConflictOutput.model_validate(raw_out).model_dump(mode="json")


def _import_via_contract(app: _FakeChartApp, raw_input: dict[str, Any]) -> dict[str, Any]:
    validated_in = CommunityImportInput.model_validate(raw_input).model_dump(mode="json")
    raw_out = asyncio.run(import_community(app, validated_in))
    return CommunityImportOutput.model_validate(raw_out).model_dump(mode="json")


def test_chart_import_rejects_syntax_error_and_unsafe_paths_without_disk_writes(tmp_path: Path) -> None:
    app = _FakeChartApp(tmp_path / "indicators", _clean_ctx())

    # Syntax error rejected before touching disk
    with pytest.raises(ContractError) as exc:
        _import_via_contract(app, {
            "itemId": "bad-syntax",
            "category": "indicator",
            "title": "Bad",
            "payload": {"slug": "bad_syntax"},
            "files": {"bad_syntax.py": "def broken(:\n    pass\n"},
        })
    assert exc.value.code == "invalid_input"
    assert not list(app.catalog.user_dir.iterdir())

    # Unsafe paths, reserved names, disallowed extensions rejected
    for bad_files in (
        {"../escape.py": VALID_PY},
        {"/abs.py": VALID_PY},
        {"CON.py": VALID_PY},
        {"evil.exe": "binary"},
        {"icon.svg": "<svg/>"},
    ):
        with pytest.raises(ContractError) as exc:
            _import_via_contract(app, {
                "itemId": "unsafe-item",
                "category": "indicator",
                "title": "Unsafe",
                "payload": {"slug": "unsafe_item"},
                "files": bad_files,
            })
        assert exc.value.code == "invalid_input", bad_files
    assert not list(app.catalog.user_dir.iterdir())


def test_chart_single_file_and_folder_collision_overwrite_and_copy(tmp_path: Path) -> None:
    app = _FakeChartApp(tmp_path / "indicators", _clean_ctx())

    # 1. Import single-file indicator (zero smoke() calls!)
    res1 = _import_via_contract(app, {
        "itemId": "rsi-plus",
        "category": "indicator",
        "title": "RSI Plus",
        "payload": {"slug": "rsi_plus"},
        "files": {"rsi_plus.py": VALID_PY},
        "conflictResolution": "ask",
    })
    assert res1["status"] == "imported"
    assert res1["importedName"] == "rsi_plus.py"
    assert res1["openTarget"] == {"module": "chart", "panelType": "main", "objectId": "indicator:user:rsi_plus.py"}
    assert (app.catalog.user_dir / "rsi_plus.py").is_file()

    # 2. Multi-file folder with same slug collides with existing single file
    folder_req = {
        "itemId": "rsi-plus",
        "category": "indicator",
        "title": "RSI Plus Folder",
        "payload": {"slug": "rsi_plus"},
        "files": {"main.py": VALID_PY, "helper.py": "FACTOR = 2\n"},
    }
    chk = _check_via_contract(app, folder_req)
    assert chk["hasConflict"] is True
    assert chk["existingName"] == "rsi_plus.py"
    assert chk["hasUnsavedEdits"] is False

    res_ask = _import_via_contract(app, {**folder_req, "conflictResolution": "ask"})
    assert res_ask["status"] == "conflict"
    assert not (app.catalog.user_dir / "rsi_plus").exists()

    # 3. Overwrite removes opposite single-file form and writes folder cleanly
    res_ow = _import_via_contract(app, {**folder_req, "conflictResolution": "overwrite"})
    assert res_ow["status"] == "imported"
    assert res_ow["importedName"] == "rsi_plus"
    assert res_ow["openTarget"]["objectId"] == "indicator:user:rsi_plus"
    assert not (app.catalog.user_dir / "rsi_plus.py").exists()
    assert (app.catalog.user_dir / "rsi_plus" / "main.py").is_file()
    assert (app.catalog.user_dir / "rsi_plus" / "helper.py").is_file()

    # 4. Copy increments suffix avoiding both single-file and folder collisions
    res_copy = _import_via_contract(app, {
        "itemId": "rsi-plus",
        "category": "indicator",
        "title": "RSI Plus Copy",
        "payload": {"slug": "rsi_plus"},
        "files": {"rsi_plus.py": VALID_PY},
        "conflictResolution": "copy",
    })
    assert res_copy["status"] == "imported"
    assert res_copy["importedName"] == "rsi_plus_2.py"
    assert res_copy["openTarget"]["objectId"] == "indicator:user:rsi_plus_2.py"
    assert (app.catalog.user_dir / "rsi_plus_2.py").is_file()

    # 5. Overwriting folder with single file removes old folder so both never coexist
    res_ow_single = _import_via_contract(app, {
        "itemId": "rsi-plus",
        "category": "indicator",
        "title": "RSI Plus Back To File",
        "payload": {"slug": "rsi_plus"},
        "files": {"rsi_plus.py": VALID_PY},
        "conflictResolution": "overwrite",
    })
    assert res_ow_single["status"] == "imported"
    assert res_ow_single["importedName"] == "rsi_plus.py"
    assert (app.catalog.user_dir / "rsi_plus.py").is_file()
    assert not (app.catalog.user_dir / "rsi_plus").exists()


def test_chart_unsaved_developer_buffers_paginated_block_overwrite(tmp_path: Path) -> None:
    user_dir = tmp_path / "indicators"
    user_dir.mkdir(parents=True)
    existing = user_dir / "rsi_plus"
    existing.mkdir()
    (existing / "main.py").write_text(VALID_PY, encoding="utf-8")

    # Dirty document appears on page 2 of paginated developer.documents.list
    dev_ctx = _PaginatedDeveloperCtx([
        {"documents": [{"uri": (existing / "main.py").as_uri(), "dirty": False, "conflict": False}], "nextCursor": "1"},
        {"documents": [{"uri": (existing / "helper.py").as_uri(), "dirty": True, "conflict": False}], "nextCursor": None},
    ])
    app = _FakeChartApp(user_dir, dev_ctx)

    req = {
        "itemId": "rsi-plus",
        "category": "indicator",
        "title": "RSI Plus",
        "payload": {"slug": "rsi_plus"},
        "files": {"rsi_plus.py": VALID_PY},
    }
    chk = _check_via_contract(app, req)
    assert chk["hasConflict"] is True
    assert chk["hasUnsavedEdits"] is True
    assert len(dev_ctx.calls) == 2

    with pytest.raises(ContractError) as exc:
        _import_via_contract(app, {**req, "conflictResolution": "overwrite"})
    assert exc.value.code == "conflict"
    assert existing.is_dir()
