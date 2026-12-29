"""The real Quant on the platform, with the test Market and without Developer: it starts in its own process,
its 27 AI-callable public actions (of 30 total, excluding 3 user-only actions) reach the AI catalog,
its private routes serve the panel, and it keeps answering while Market is down."""

from __future__ import annotations

import json
from pathlib import Path

from tests.platform.harness import real_modules, route, run

CONTRACT = json.loads(
    (Path(__file__).resolve().parents[2] / "modules" / "quant" / "public" / "contract.json").read_text(encoding="utf-8")
)


def test_quant_runs_without_developer_and_keeps_answering_while_market_is_down(tmp_path):
    async def scenario():
        async with real_modules(tmp_path, "quant") as platform:
            workspace = await platform.workspace()

            tools = {tool["name"] for tool in await platform.ai_tools("quant")}
            user_only = {
                name for name, spec in CONTRACT["actions"].items()
                if "ai" not in spec.get("callers", ["ai", "user", "module"])
            }
            assert user_only == {"optional_packages.install", "optional_packages.uninstall", "import_community"}
            ai_declared = {"quant." + name for name in CONTRACT["actions"] if name not in user_only}
            assert len(CONTRACT["actions"]) == 30
            assert len(ai_declared) == 27
            assert ai_declared <= tools
            assert "quant.optional_packages.install" not in tools
            assert "quant.optional_packages.uninstall" not in tools
            assert "quant.import_community" not in tools
            assert "quant.navigate_object" not in tools

            signal = await platform.host.ai.invoke(
                {"origin": "ai", "module": None, "workspaceId": workspace, "ai": {"client": "test"}},
                "quant.create_object",
                {"kind": "signal", "name": "Compact signal"},
            )
            assert signal["objectId"] and (signal["kind"], signal["version"], signal["name"]) == (
                "signal",
                1,
                "Compact signal",
            )

            presets = (await route(platform, "quant", "GET", "/resources/presets", workspace))["items"]
            strategies = [item for item in presets if item["kind"] == "strategy"]
            assert [item["id"] for item in strategies] == [
                "strategy_ma_cross",
                "strategy_momentum",
                "strategy_mean_reversion",
                "strategy_signal_long_only",
                "strategy_allocation_rebalance",
                "strategy_funding_carry",
                "strategy_quote_spread_scalper",
                "strategy_trade_flow_momentum",
            ]

            created = await route(
                platform,
                "quant",
                "POST",
                "/objects",
                workspace,
                {"kind": "strategy", "preset": "strategy_ma_cross", "folder": "Signals"},
            )
            assert created["folder"] == "Signals"
            code = await route(platform, "quant", "GET", f"/objects/{created['objectId']}?part=code", workspace)
            code_text = "".join(f.get("text") or "" for f in (code.get("files") or []))
            assert "class Strategy" in code_text

            mine = await platform.call(
                "quant.create_object",
                {"kind": "strategy", "copyOf": created["objectId"], "name": "Mine"},
                workspace=workspace,
            )
            assert mine["name"] == "Mine"

            market = platform.process("market")
            exited = market.process
            market.job.terminate()
            await exited.wait()
            listed = await route(platform, "quant", "GET", "/objects?kind=strategy", workspace)
            assert {item["name"] for item in listed["items"]} == {created["name"], "Mine"}
            via_action = await platform.call("quant.list_objects", {"kind": "strategy"}, workspace=workspace)
            assert {item["name"] for item in via_action["items"]} == {created["name"], "Mine"}
            await platform.ready("market", seconds=20)

    run(scenario())


def test_quant_updates_code_and_validates_with_developer_present(tmp_path):
    async def scenario():
        async with real_modules(tmp_path, "quant", "developer") as platform:
            workspace = await platform.workspace()
            obj = await route(
                platform,
                "quant",
                "POST",
                "/objects",
                workspace,
                {"kind": "strategy", "preset": "strategy_ma_cross"},
            )
            code_res = await platform.call(
                "quant.read_object", {"objectId": obj["objectId"], "part": "code"}, workspace=workspace
            )
            code_text = "".join(f.get("text") or "" for f in (code_res.get("files") or []))
            checked = await platform.call(
                "quant.validate_object",
                {"mode": "code", "objectId": obj["objectId"], "code": code_text},
                workspace=workspace,
            )
            assert checked["valid"] is True and checked["errors"] == []

            updated = await platform.call(
                "quant.update_object",
                {"objectId": obj["objectId"], "name": "Updated MA Cross", "params": {"fast": 12, "slow": 40}},
                workspace=workspace,
            )
            assert updated["name"] == "Updated MA Cross"
            assert updated["version"] == 2

    run(scenario())
