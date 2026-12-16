"""The Quant panel and Agent both call the same creation path."""
from datetime import UTC, datetime

from modules.quant.backend.new_defaults import months_back
from modules.quant.native.strategy_presets import PRESETS, default_since_2y
from tests.platform.harness import real_modules, route, run


def test_quant_defaults_in_panel_and_agent(tmp_path):
    async def scenario():
        async with real_modules(tmp_path, "quant") as platform:
            ws = await platform.workspace()
            actor = {"origin": "ai", "module": None, "workspaceId": ws, "ai": {"client": "test"}}
            scope = {"module": "quant", "workspaceId": "global"}

            async def create(**args):
                return await platform.host.ai.invoke(actor, "quant.create_object", args)

            async def read(obj, part="summary"):
                return await platform.call("quant.read_object", {"objectId": obj["objectId"], "part": part}, workspace=ws)

            async def code(obj):
                return (await read(obj, "code"))["files"][0]["text"].replace("\r\n", "\n")

            original = await create(kind="strategy")
            assert await code(original) == PRESETS["strategy_ma_cross"]["source"]
            assert original["settings"]["data"]["since"] == default_since_2y()
            assert original["settings"]["run"]["fill"] == "nextOpen"
            prior = (await platform.call("platform.settings.read", scope))["values"]
            patch = dict(defaultStrategy="strategy_mean_reversion", defaultSignal="signal_reversal_5d",
                         defaultAllocation="allocation_hrp", backtestMonths=3, backtestCapital=30000, backtestFill="nextClose")
            await platform.call("platform.settings.write", {**scope, "values": patch})
            panel = await route(platform, "quant", "POST", "/objects", ws, {"kind": "strategy"})
            agent = await create(kind="strategy", data={"symbols": ["CN:600036.SH"]})
            for obj in (panel, agent):
                assert await code(obj) == PRESETS["strategy_mean_reversion"]["source"]
                config = obj["settings"]
                assert config["data"]["since"] == months_back(3, datetime.now(UTC))
                assert config["run"]["capital"] == 30000 and config["run"]["fill"] == "nextClose"
            assert agent["settings"]["data"]["symbols"] == ["CN:600036.SH"]
            overrides = await create(kind="strategy", preset="strategy_momentum",
                                     data={"since": "2020-02-10"}, run={"capital": 40000, "fill": "nextOpen"})
            assert await code(overrides) == PRESETS["strategy_momentum"]["source"]
            assert overrides["settings"]["run"]["capital"] == 40000
            assert overrides["settings"]["run"]["fill"] == "nextOpen"
            assert overrides["settings"]["data"]["since"] == "2020-02-10"
            partial = await create(kind="strategy", run={"capital": 80000})
            assert (await read(partial))["settings"]["run"]["fill"] == "nextClose"
            assert partial["settings"]["run"]["capital"] == 80000
            assert await code(partial) == PRESETS["strategy_mean_reversion"]["source"]
            assert (await create(kind="signal"))["settings"]["formula"].startswith("-CSRank")
            assert (await create(kind="allocation"))["settings"]["params"]["objective"] == "hrp"
            assert (await create(kind="signal", mode="formula", formula="$close"))["settings"]["formula"] == "$close"
            assert (await create(kind="strategy", copyOf=original["objectId"]))["settings"] == original["settings"]
            assert (await read(original))["settings"] == original["settings"]
            await platform.call("platform.settings.write", {**scope, "values": {k: prior[k]["value"] for k in patch}})
            assert (await create(kind="strategy"))["settings"] == original["settings"]
            assert (await read(agent))["settings"] == agent["settings"]

    run(scenario())
