"""Unit tests for Market community screener import, AST-only script check, and 4-layer sortBy/sortDir/groupBy/columns."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from talyx_sdk import ContractError

from modules.market.backend.community_import import import_community
from modules.market.backend.public_inputs import (
    CommunityImportInput,
    ReadCryptoAggregateSeries,
    ScreenMigrateRecord,
    ScreenSave,
    ScreenSaveScript,
)
from modules.market.backend.public_results import (
    CommunityImportResult,
    SavedScreenRecord,
    SavedScreenSummary,
)
from modules.market.backend.screener_parts.output import resolve_column_value, select_output_columns
from modules.market.backend.screens import Screens
from modules.market.backend.workspace_store import WorkspaceStore


def _make_market(tmp_path: Path):
    ws_store = WorkspaceStore(tmp_path / "workspace.sqlite")
    market = SimpleNamespace(root=tmp_path)
    market.screens = Screens(market, ws_store, user_dir=tmp_path / "user")
    return market, ws_store


def _import_via_contract(market, raw_input: dict, workspace: str | None) -> dict:
    validated_in = CommunityImportInput.model_validate(raw_input).model_dump(mode="json")
    raw_out = asyncio.run(import_community(market, validated_in, workspace))
    return CommunityImportResult.model_validate(raw_out).model_dump(mode="json")


def test_market_community_rejects_watchlist_and_bad_conditions_and_normalizes_market_case(tmp_path: Path) -> None:
    market, ws_store = _make_market(tmp_path)
    try:
        # 1. Watchlist scope rejected
        for bad_scope in (
            {"kind": "watchlist", "watchlistId": "wl-1"},
            {"kind": "market", "market": "US", "watchlistId": "wl-1"},
        ):
            with pytest.raises(ContractError) as exc:
                _import_via_contract(market, {
                    "itemId": "wl-screen",
                    "category": "screener",
                    "title": "Bad WL",
                    "payload": {
                        "mode": "formula",
                        "scope": bad_scope,
                        "formula": "pct > 0",
                    },
                }, "ws-1")
            assert exc.value.code == "invalid_input"

        # 2. Legacy `value` field or incomplete between rejected by condition_to_formula check
        for bad_cond in (
            {"field": "pe_ttm", "op": "between", "value": [0, 18]},
            {"field": "pe_ttm", "op": "between", "lo": 0},
            {"field": "pct", "op": ">"},
        ):
            with pytest.raises(ContractError) as exc:
                _import_via_contract(market, {
                    "itemId": "bad-cond",
                    "category": "screener",
                    "title": "Bad Cond",
                    "payload": {
                        "mode": "conditions",
                        "scope": {"kind": "market", "market": "us"},
                        "conditions": [bad_cond],
                    },
                }, "ws-1")
            assert exc.value.code == "invalid_input"

        # 3. Valid conditions with lowercase market "us" -> normalized to "US", plus 4 display fields preserved
        res = _import_via_contract(market, {
            "itemId": "us-value",
            "category": "screener",
            "title": "US Value",
            "payload": {
                "mode": "conditions",
                "scope": {"kind": "market", "market": "us"},
                "conditions": [
                    {"field": "pe_ttm", "op": "between", "lo": 0, "hi": 18},
                    {"field": "roe_ttm", "op": ">=", "rhs": 0.15},
                ],
                "sortBy": "roe_ttm",
                "sortDir": "desc",
                "groupBy": "industry",
                "columns": ["pe_ttm", "roe_ttm", "market_cap"],
            },
        }, "ws-1")
        assert res["status"] == "imported"
        assert res["openTarget"]["module"] == "market"
        assert res["openTarget"]["panelType"] == "main"
        assert res["openTarget"]["objectId"].startswith("screen:sc-")

        screen_id = res["openTarget"]["objectId"].removeprefix("screen:")
        loaded = market.screens.get("ws-1", screen_id)
        assert loaded["scope"]["market"] == "US"
        assert loaded["sortBy"] == "roe_ttm"
        assert loaded["sortDir"] == "desc"
        assert loaded["groupBy"] == "industry"
        assert loaded["columns"] == ["pe_ttm", "roe_ttm", "market_cap"]
    finally:
        ws_store.close()


def test_market_community_script_zero_execution_and_four_layer_schema_roundtrip(tmp_path: Path) -> None:
    market, ws_store = _make_market(tmp_path)
    sentinel = tmp_path / "should_not_exist.txt"
    try:
        # Script with side-effect at top level MUST NOT be executed during import!
        script_code = (
            'SCREEN = {"lookback_days": 90, "fields": ["close", "volume"], "adjusted": True}\n'
            f'open({str(sentinel)!r}, "w").write("EXECUTED")\n'
            "def screen(m):\n"
            "    return []\n"
        )
        res = _import_via_contract(market, {
            "itemId": "script-breakout",
            "category": "screener",
            "title": "Breakout Script",
            "payload": {
                "mode": "script",
                "scope": {"kind": "market", "market": "cn"},
                "sortBy": "pct",
                "sortDir": "asc",
                "groupBy": "industry",
                "columns": ["pct", "turnover"],
            },
            "files": {"breakout.py": script_code},
        }, "ws-1")
        assert res["status"] == "imported"
        assert not sentinel.exists(), "Community script import must NEVER execute Python code"
        screen_id = res["openTarget"]["objectId"].removeprefix("screen:")

        # Read via public read_action (list & one) and validate against Pydantic models
        listed = asyncio.run(market.screens.read_action({"view": "list"}, "ws-1"))
        summary = SavedScreenSummary.model_validate(listed["screens"][0])
        assert summary.sortBy == "pct"
        assert summary.sortDir == "asc"
        assert summary.groupBy == "industry"
        assert summary.columns == ["pct", "turnover"]

        detail = asyncio.run(market.screens.read_action({"view": "one", "screenId": screen_id}, "ws-1"))
        record = SavedScreenRecord.model_validate(detail["screen"])
        assert record.scope["market"] == "CN"
        assert record.sortBy == "pct"
        assert record.sortDir == "asc"
        assert record.groupBy == "industry"
        assert record.columns == ["pct", "turnover"]

        # Verify ScreenSave, ScreenSaveScript, and ScreenMigrateRecord accept and round-trip all 4 fields
        save_in = ScreenSave(
            op="save",
            name="Formula Saved",
            mode="formula",
            scope={"kind": "market", "market": "US"},
            formula="pct > 2",
            sortBy="turnover",
            sortDir="desc",
            groupBy="industry",
            columns=["turnover", "pe_ttm"],
        )
        saved_out = asyncio.run(market.screens.write_action({"operation": save_in.model_dump(mode="json")}, "ws-1"))
        assert saved_out["screen"]["sortBy"] == "turnover"
        assert saved_out["screen"]["sortDir"] == "desc"
        assert saved_out["screen"]["groupBy"] == "industry"
        assert saved_out["screen"]["columns"] == ["turnover", "pe_ttm"]

        script_in = ScreenSaveScript(
            op="save_script",
            name="Script Saved",
            scope={"kind": "market", "market": "US"},
            script='SCREEN = {"lookback_days": 30, "fields": ["close"], "adjusted": True}\ndef screen(m): return []\n',
            sortBy="last",
            sortDir="asc",
            groupBy="sector",
            columns=["last"],
        )
        script_out = asyncio.run(market.screens.write_action({"operation": script_in.model_dump(mode="json")}, "ws-1"))
        assert script_out["screen"]["sortBy"] == "last"
        assert script_out["screen"]["sortDir"] == "asc"
        assert script_out["screen"]["groupBy"] == "sector"
        assert script_out["screen"]["columns"] == ["last"]

        mig_rec = ScreenMigrateRecord(
            id="sc-migrated1",
            name="Migrated",
            mode="formula",
            scope={"kind": "market", "market": "CN"},
            formula="pct > 0",
            sortBy="pct",
            sortDir="desc",
            groupBy="industry",
            columns=["pct"],
        )
        mig_out = asyncio.run(market.screens.write_action(
            {"operation": {"op": "migrate", "workspaces": [{"workspaceId": "ws-2", "screens": [mig_rec.model_dump(mode="json")]}]}},
            None,
        ))
        assert mig_out["migrated"] == 1
        migrated = market.screens.get("ws-2", "sc-migrated1")
        assert migrated["sortBy"] == "pct"
        assert migrated["sortDir"] == "desc"
        assert migrated["groupBy"] == "industry"
        assert migrated["columns"] == ["pct"]
    finally:
        ws_store.close()


def test_read_crypto_aggregate_series_validator_and_screener_groupby_column() -> None:
    # P0 regression: ReadCryptoAggregateSeries MUST reject missing coin & instrumentId
    with pytest.raises(ValidationError):
        ReadCryptoAggregateSeries(metric="open_interest", timeframe="1h")

    # Valid with coin or instrumentId
    ok_coin = ReadCryptoAggregateSeries(coin="BTC", metric="open_interest", timeframe="1h")
    assert ok_coin.coin == "BTC"
    ok_inst = ReadCryptoAggregateSeries(instrumentId="binance:BTC/USDT:USDT", metric="funding_rate", timeframe="4h")
    assert ok_inst.instrumentId == "binance:BTC/USDT:USDT"

    # CommunityImportInput must validate cleanly without coin/instrumentId
    ci = CommunityImportInput.model_validate({
        "itemId": "us-value",
        "category": "screener",
        "title": "US Value",
    })
    assert ci.itemId == "us-value"

    # Non-pool screens with groupBy="industry" / "sector" include the groupBy column in output
    cols = select_output_columns(
        needs_orderflow=False,
        needs_poc=False,
        fin_metrics=set(),
        pool_name=None,
        scope={"kind": "market", "market": "US"},
        extra_columns=["pe_ttm"],
        script_extra={},
        group_by="industry",
    )
    assert "industry" in cols

    fake_ctx = SimpleNamespace(
        symbols=["AAPL", "MSFT"],
        instrument_ids=["us:AAPL", "us:MSFT"],
        names=["Apple", "Microsoft"],
        venues=["US", "US"],
        industries=["Technology", ""],
        snapshots={},
        raw={},
        metric_1d=lambda _k: None,
    )
    assert resolve_column_value(fake_ctx, "industry", 0, {}, {}) == "Technology"
    assert resolve_column_value(fake_ctx, "sector", 0, {}, {}) == "Technology"
    assert resolve_column_value(fake_ctx, "industry", 1, {}, {}) is None
    assert resolve_column_value(fake_ctx, "sector", 1, {}, {}) is None
