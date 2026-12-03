import asyncio

from langchain_core.messages import AIMessage

from tests.unit.test_agent_runtime import WORKSPACE, agent, settled


def test_quant_result_creates_one_completed_chat(tmp_path):
    async def check():
        async with agent(tmp_path, [AIMessage(content="Quant result explained")]) as (service, platform):
            reviews = service.bots.worker.quant_reviews
            event = {"type": "quant.research_completed", "workspaceId": WORKSPACE,
                     "payload": {"state": "completed", "runId": "run-example"}}
            async def read(name, value, *, workspace=None):
                if name == "quant.read_run":
                    assert workspace == WORKSPACE and value == {"runId": "run-example"}
                    return {"objectName": "Momentum", "number": 4, "runId": value["runId"], "numbers": {"rankIc": 0.0198}}
                return await platform.call(name, value, workspace=workspace)
            service.ctx.call = read
            await reviews.consume(WORKSPACE, {**event, "payload": {"state": "failed", "runId": "failed"}}, "a")
            await reviews.consume(WORKSPACE, event, "b")
            await reviews.consume(WORKSPACE, event, "b")
            items = service.store.list(WORKSPACE)["items"]
            assert len(items) == 1 and "Momentum #4" in items[0]["title"]
            assert items[0]["modelId"] == "model" and items[0]["permission"] == "read_only"
            cid = items[0]["id"]
            snapshot = await settled(service, cid)
            assert "Quant result explained" in str(snapshot)
            assert "0.0198" in str(snapshot) and "run-example" in str(snapshot)
            service.store.configure_defaults({"quantRunAnalysis": False}, WORKSPACE)
            await reviews.consume(WORKSPACE, {**event, "payload": {"state": "completed", "runId": "off"}}, "c")
            assert len(service.store.list(WORKSPACE)["items"]) == 1
            assert reviews.store.db.execute("SELECT cursor FROM quant_review_cursor").fetchone()[0] == "c"
    asyncio.run(check())
