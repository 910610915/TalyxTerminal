import asyncio

import pytest
from langchain_core.messages import AIMessage
from talyx_sdk import ContractError

from modules.agent.backend.quant_reviews import STOCK_RESEARCH_GUIDE
from tests.unit.test_agent_runtime import CATALOG, WORKSPACE, agent, call, settled


@pytest.mark.parametrize(("kind", "guide"), [
    ("factor", "高分组"), ("model", "预测目标"), ("allocation", "风险贡献"), ("strategy", "同期是否跑赢基准"),
])
def test_quant_result_creates_one_completed_chat(tmp_path, kind, guide):
    async def check():
        async with agent(tmp_path, [AIMessage(content="Quant result explained")]) as (service, platform):
            reviews = service.bots.worker.quant_reviews
            event = {"type": "quant.research_completed", "workspaceId": WORKSPACE,
                     "payload": {"state": "completed", "runId": "run-example"}}
            async def read(name, value, *, workspace=None):
                if name == "platform.ai.call" and value["action"] == "quant.read_run":
                    assert value["workspaceId"] == WORKSPACE and value["input"] == {"runId": "run-example"}
                    return {"result": {"kind": kind, "runKind": "heldOut", "objectName": "Momentum", "number": 4, "runId": "run-example", "numbers": {"rankIc": 0.0198}}}
                return await platform.call(name, value, workspace=workspace)
            service.ctx.call = read
            await reviews.consume(WORKSPACE, {**event, "payload": {"state": "failed", "runId": "failed"}}, "a")
            await reviews.consume(WORKSPACE, event, "b")
            await reviews.consume(WORKSPACE, event, "b")
            items = service.store.list(WORKSPACE)["items"]
            assert len(items) == 1 and "Momentum #4" in items[0]["title"]
            assert items[0]["modelId"] == "model"
            assert items[0]["permission"] == service.store.defaults(WORKSPACE)["defaultPermission"]
            cid = items[0]["id"]
            snapshot = await settled(service, cid)
            assert await reviews.manual(WORKSPACE, "run-example") == cid
            assert STOCK_RESEARCH_GUIDE in snapshot["turns"][0]["text"]
            assert guide in str(snapshot) and "留出期验证" in str(snapshot)
            assert "Quant result explained" in str(snapshot)
            assert "0.0198" in str(snapshot) and "run-example" in str(snapshot)
            service.store.configure_defaults({"quantRunAnalysis": False}, WORKSPACE)
            await reviews.consume(WORKSPACE, {**event, "payload": {"state": "completed", "runId": "off"}}, "c")
            assert len(service.store.list(WORKSPACE)["items"]) == 1
            assert reviews.store.db.execute("SELECT cursor FROM quant_review_cursor").fetchone()[0] == "c"
    asyncio.run(check())


@pytest.mark.parametrize("automatic", [True, False])
@pytest.mark.parametrize("override", [None, "read_only", "auto"])
def test_analysis_inherits_chat_permission_for_web_search(tmp_path, monkeypatch, automatic, override):
    from tests.unit import test_agent_runtime as runtime

    search = {"name": "agent.search_web", "description": "Search the web", "task": False,
              "effects": ["read", "external"], "input": {"type": "object", "properties": {
                  "mode": {"type": "string"}, "query": {"type": "string"}}}}
    monkeypatch.setattr(runtime, "CATALOG", [*CATALOG, search])

    async def check():
        request = call("agent.search_web", {"mode": "search", "query": "徐工机械 000425"}, "web1")
        async with agent(tmp_path, [request, AIMessage(content="Reviewed")]) as (service, platform):
            reviews = service.bots.worker.quant_reviews
            service.configure_defaults({"defaultPermission": "full"})
            if override:
                service.configure_defaults({"defaultPermission": override}, WORKSPACE)

            async def read(name, value, *, workspace=None):
                if name == "platform.ai.catalog" and "module" not in value and "action" not in value:
                    index = await platform.call(name, value, workspace=workspace)
                    index["modules"].append({"module": "agent", "guide": None, "docs": []})
                    return index
                if name == "platform.ai.call" and value["action"] == "quant.read_run":
                    return {"result": {"state": "completed", "kind": "strategy", "objectName": "000425.SZ",
                                       "number": 1, "runId": "q1"}}
                if name == "platform.ai.call" and value["action"] == "agent.search_web":
                    platform.calls.append(value)
                    return {"result": {"sources": []}, "callId": "web1"}
                return await platform.call(name, value, workspace=workspace)

            service.ctx.call = read
            if automatic:
                await reviews.consume(WORKSPACE, {"workspaceId": WORKSPACE, "type": "quant.research_completed",
                                      "payload": {"runId": "q1", "state": "completed"}}, "a")
                cid = service.store.list(WORKSPACE)["items"][0]["id"]
            else:
                cid = await reviews.manual(WORKSPACE, "q1")
            snapshot = await settled(service, cid)
            assert service.store.conversation(cid, WORKSPACE)["permission"] == (override or "full")
            asks = override == "read_only"
            assert snapshot["turns"][0]["state"] == ("waiting_approval" if asks else "completed")
            assert [v["action"] for v in platform.calls] == ([] if asks else ["agent.search_web"])
            service.update_conversation(cid, WORKSPACE, {"permission": "read_only"})
            assert await reviews.manual(WORKSPACE, "q1") == cid
            assert service.store.conversation(cid, WORKSPACE)["permission"] == "read_only"
    asyncio.run(check())


def test_history_uses_selected_run_once_and_reopens_legacy_chat(tmp_path):
    async def check():
        async with agent(tmp_path, [AIMessage(content="Historical analysis")]) as (service, _):
            reviews = service.bots.worker.quant_reviews
            service.store.configure_defaults({"quantRunAnalysis": False}, WORKSPACE)
            async def read(name, args, *, workspace=None):
                assert name == "platform.ai.call" and args["action"] == "quant.read_run"
                assert args["workspaceId"] == WORKSPACE and args["input"] == {"runId": "history-4"}
                return {"result": {"state": "completed", "runId": "history-4", "number": 4, "objectName": "Momentum",
                                   "numbers": {"rankIc": 0.0198}}}
            service.ctx.call = read
            first, second = await asyncio.gather(*(reviews.manual(WORKSPACE, "history-4") for _ in range(2)))
            assert first == second
            snapshot = await settled(service, first)
            assert STOCK_RESEARCH_GUIDE in snapshot["turns"][0]["text"]
            assert "0.0198" in str(snapshot)
            with service.store.transaction():
                service.store.db.execute("UPDATE quant_review_runs SET conversation=NULL")
            assert await reviews.manual(WORKSPACE, "history-4") == first
            assert len(service.store.list(WORKSPACE)["items"]) == 1
    asyncio.run(check())


def test_history_explains_failure_and_waits_for_running_task(tmp_path):
    async def check():
        async with agent(tmp_path, [AIMessage(content="Failure explained")]) as (service, _):
            reviews = service.bots.worker.quant_reviews
            async def read(name, args, *, workspace=None):
                assert name == "platform.ai.call" and args["action"] == "quant.read_run"
                run_id = args["input"]["runId"]
                return {"result": {"state": run_id, "runId": run_id, "failure": {"message": "too few symbols"}}}
            service.ctx.call = read
            with pytest.raises(ContractError):
                await reviews.manual(WORKSPACE, "running")
            cid = await reviews.manual(WORKSPACE, "failed")
            snapshot = await settled(service, cid)
            assert STOCK_RESEARCH_GUIDE not in snapshot["turns"][0]["text"]
            assert "too few symbols" in str(snapshot) and "未完成" in str(snapshot)
            assert len(service.store.list(WORKSPACE)["items"]) == 1
    asyncio.run(check())


def test_old_review_explicitly_adds_latest_research_once(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from modules.agent.backend import entry
    from modules.agent.backend.quant_reviews import PROMPT

    async def check():
        async with agent(tmp_path, [AIMessage(content="Updated analysis")]) as (service, _):
            monkeypatch.setattr(entry, "service", service)
            reviews = service.bots.worker.quant_reviews
            cid = service.store.create(WORKSPACE, model="model")["id"]
            with service.store.transaction():
                turn = service.store.new_turn(cid, WORKSPACE, PROMPT + "\n\n运行 old · Momentum #4")
                service.store.state(turn["id"], "completed")
                reviews.link_chat(WORKSPACE, "old", cid)
            call = SimpleNamespace(workspace_id=WORKSPACE)
            request = entry.QuantReviewInput(runId="old")
            result = await entry.review_quant_run(request, call)
            assert result.canUpdateResearch and result.conversationId == cid
            assert len(service.store.read(cid, WORKSPACE)["turns"]) == 1
            request.updateResearch = True
            for _ in range(2):
                assert not (await entry.review_quant_run(request, call)).canUpdateResearch
            snapshot = await settled(service, cid)
            assert len(snapshot["turns"]) == 2
            assert STOCK_RESEARCH_GUIDE in snapshot["turns"][-1]["text"]
            assert not (await entry.review_quant_run(request, call)).canUpdateResearch
    asyncio.run(check())
