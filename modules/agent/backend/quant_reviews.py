"""Turn successful Quant research facts into chats in the workspace that owns the run."""

import asyncio
import logging

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from .store import encode

log = logging.getLogger(__name__)
SOURCE = "quant.research_facts"
PROMPT = """请用中文为刚开始学习量化的用户详细解析这次已完成的实验。先从这次运行的数据中给出结论，再解释依据。
通过 quant.read_run 读取指定运行的实际设置、指标和检查；需要曲线或分组数据时读取它列出的结果部分和表。
说明研究对象、日期、样本内外和成本口径。逐项解释有意义的指标、数值、单位，以及图线代表什么。
因子实验说明分组顺序、Rank IC、相对和绝对收益、多空收益与回撤；模型、配置或策略实验则按各自的目标解读。
区分本次结果与历史对照，指出待复核项、数据不足和结论的适用范围。只解读现有结果，不启动新实验。"""


class QuantReviews:
    def __init__(self, agent):
        self.agent = agent
        self.store = agent.store
        self.tasks = {}
        with self.store.transaction():
            self.store.db.execute("CREATE TABLE IF NOT EXISTS quant_review_cursor(workspace TEXT PRIMARY KEY, cursor TEXT)")
            self.store.db.execute("CREATE TABLE IF NOT EXISTS quant_review_runs(workspace TEXT, run TEXT, PRIMARY KEY(workspace,run))")

    def start(self, workspace):
        if workspace not in self.tasks or self.tasks[workspace].done():
            self.tasks[workspace] = asyncio.create_task(self.follow(workspace))

    async def stop(self, workspace):
        task = self.tasks.pop(workspace, None)
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def follow(self, workspace):
        while True:
            row = self.store.db.execute("SELECT cursor FROM quant_review_cursor WHERE workspace=?", (workspace,)).fetchone()
            try:
                stream = await self.agent.ctx.subscribe(SOURCE, {}, workspace=workspace, cursor=row[0] if row else None)
                try:
                    async for event in stream:
                        await self.consume(workspace, event, stream.cursor)
                finally:
                    await stream.close()
            except Exception:
                log.exception("Quant result subscription interrupted for workspace %s", workspace)
            await asyncio.sleep(5)

    async def consume(self, workspace, event, cursor):
        payload = event.get("payload", {})
        run_id = payload.get("runId")
        review = (event.get("workspaceId") == workspace and event.get("type") == "quant.research_completed"
                  and payload.get("state") == "completed" and run_id and self.store.defaults(workspace)["quantRunAnalysis"])
        db = self.store.db
        seen = db.execute("SELECT 1 FROM quant_review_runs WHERE workspace=? AND run=?", (workspace, run_id)).fetchone() if review else None
        summary = None
        models = []
        if review and not seen:
            try:
                summary = await self.agent.ctx.call("quant.read_run", {"runId": run_id}, workspace=workspace)
            except ContractError as error:
                if error.code not in {"not_found", "target_gone"}:
                    # The chat can still read the named run when the provider is back.
                    log.warning("Quant summary unavailable for %s: %s", run_id, error.code)
                    summary = {"runId": run_id}
            if summary is not None:
                models = await asyncio.to_thread(self.agent.catalogue.list_models)

        chat_id = None
        with self.store.transaction():
            if summary is not None and self.store.defaults(workspace)["quantRunAnalysis"]:
                if db.execute("INSERT OR IGNORE INTO quant_review_runs VALUES (?,?)", (workspace, run_id)).rowcount:
                    chat_id = self.create_chat(workspace, run_id, summary, models)
            db.execute("INSERT OR REPLACE INTO quant_review_cursor VALUES (?,?)", (workspace, cursor))
        if chat_id is not None:
            self.agent.schedule(chat_id)

    def create_chat(self, workspace, run_id, summary, models):
        choices = [m["id"] for m in models if m.get("tools") is not False]
        default = self.store.defaults(workspace)["modelId"]
        model = default if default in choices else next(iter(choices), None)
        title = t("Quant analysis · {name} #{number}", name=summary.get("objectName", ""), number=summary.get("number", run_id))
        facts = {key: summary[key] for key in ("runId", "kind", "runKind", "tested", "heldOutFrom", "numbers") if key in summary}
        text = PROMPT + "\n\n运行 " + run_id + " · " + title + "\n" + encode(facts)
        chat_id = self.store.create(workspace, title=title, model=model)["id"]
        self.store.update(chat_id, workspace, {"permission": "read_only"})
        turn = self.store.new_turn(chat_id, workspace, text)
        self.agent.record_user(turn)
        try:
            self.agent.admit(chat_id, workspace)
        except ContractError as error:
            problem = error.to_dict()
            self.store.state(turn["id"], "failed", error=problem)
            self.store.card(chat_id, turn["id"], {"id": "error_" + turn["id"], "type": "error", **problem})
            return None
        return chat_id
