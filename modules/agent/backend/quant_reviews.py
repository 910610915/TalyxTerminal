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


STOCK_RESEARCH_GUIDE = """先从本次运行确认研究对象、股票代码和名称、信号或调仓时点、回测截止日。按需用 quant.read_run_table 读取本次运行列出的调仓、成交或因子截面表。
单股就查该股票。Top N 策略优先查最近一次调仓选出的股票，区分目标名单和实际成交持仓。仅有因子分组或模型排名时，标明候选股及排名日期；股票池很大时，说明选取哪些代表股票及依据。无法确认标的时说明缺失，勿拿当前图表股票代替。没有股票的实验跳过个股检索。
确认股票后，先对相关股票调用 market.read_intelligence，symbol 用带交易所后缀的代码，asOf 用当次决策的带时区时间。引用返回的来源并说明覆盖缺口。再使用 agent.search_web 按公司名和代码查询相关新闻、公告和财报，优先核对交易所公告、公司披露和财报原文。结合持仓和行业，说明与标的直接相关的政策或社会事件。每项事实附来源链接、首次公开时间，财报另列报告期。
对每个分析时点分列「调仓时已公开」与「调仓后新消息」；无调仓记录时以信号时点为界。比较首次公开时间与当时做决定的时间，若盘中调仓，同日盘后披露归入后续消息；只有日期而先后不明时标为待核实。回测截止后才披露的信息仅用于最新变化。
结合量化排名、收益和回撤，解释哪些事实支持原信号、哪些提示相反风险。区分事后解读与策略实际使用的输入，不因时间相近就认定因果。若搜索不可用、权限未获准或查不到可靠来源，说明哪些资料缺失，继续解读已核实的运行结果。"""

RESULT_GUIDES = {
    "factor": "结合分组收益曲线解释高分组和低分组、Rank IC 的方向与强度、换手和扣费表现。区分因子检验与可交易组合。",
    "model": "说明预测目标、训练和测试窗口、样本外 Rank IC、基线对照与各窗口稳定性。区分预测评分和实际组合收益。",
    "allocation": "解释权重如何分配、集中度和风险贡献、换手成本、回撤与相对基准表现。",
    "strategy": "先回答扣费后累计和年化收益、最大回撤、同期是否跑赢基准。核对基准和费用口径，再解释调仓、交易和贡献来源。",
}
VALIDATION_GUIDES = {
    "sweep": "说明比较了哪些组合、选择参数的依据以及多次试验的影响。",
    "walkForward": "逐窗口区分训练期和测试期，说明各段样本外表现与稳定性。",
    "heldOut": "分别列出原实验和留出期验证的区间与表现，只用留出期结果评价样本外表现。",
}


class QuantReviews:
    def __init__(self, agent):
        self.agent = agent
        self.store = agent.store
        self.tasks = {}
        with self.store.transaction():
            self.store.db.execute("CREATE TABLE IF NOT EXISTS quant_review_cursor(workspace TEXT PRIMARY KEY, cursor TEXT)")
            self.store.db.execute("CREATE TABLE IF NOT EXISTS quant_review_runs(workspace TEXT, run TEXT, PRIMARY KEY(workspace,run))")

            columns = self.store.db.execute("PRAGMA table_info(quant_review_runs)").fetchall()
            if not any(column[1] == "conversation" for column in columns):
                self.store.db.execute("ALTER TABLE quant_review_runs ADD COLUMN conversation TEXT")

    def existing_chat(self, workspace, run_id):
        row = self.store.db.execute(
            "SELECT conversation FROM quant_review_runs WHERE workspace=? AND run=?", (workspace, run_id)
        ).fetchone()
        if not row:
            return None
        if row[0]:
            chat = self.store.db.execute("SELECT id FROM conversations WHERE workspace=? AND id=?", (workspace, row[0])).fetchone()
        else:
            # Older versions stored only a marker. Match the exact prompt and run in that workspace.
            prefix = PROMPT + "\n\n运行 " + run_id + " · "
            chat = self.store.db.execute(
                "SELECT c.id FROM conversations c JOIN turns t ON t.conversation=c.id "
                "WHERE c.workspace=? AND instr(json_extract(t.value,'$.text'),?)=1 ORDER BY t.created LIMIT 1",
                (workspace, prefix)
            ).fetchone()
            if chat:
                self.link_chat(workspace, run_id, chat[0])
        return chat[0] if chat else None

    def needs_stock_research(self, chat_id):
        if self.store.active(chat_id):
            return False
        # Only completed research chats created before the stock-research prompt need this follow-up.
        row = self.store.db.execute(
            "SELECT json_extract(value,'$.text') FROM turns WHERE conversation=? ORDER BY created LIMIT 1", (chat_id,)
        ).fetchone()
        return bool(row and row[0].startswith(PROMPT) and not self.store.db.execute(
            "SELECT 1 FROM turns WHERE conversation=? AND instr(json_extract(value,'$.text'),?)>0 LIMIT 1",
            (chat_id, STOCK_RESEARCH_GUIDE)
        ).fetchone())

    def link_chat(self, workspace, run_id, chat_id):
        self.store.db.execute("INSERT OR REPLACE INTO quant_review_runs(workspace,run,conversation) VALUES (?,?,?)",
                              (workspace, run_id, chat_id))

    async def read_summary(self, workspace, run_id):
        receipt = await self.agent.ai_call({"workspaceId": workspace, "conversationId": None},
                                           "quant.read_run", {"runId": run_id})
        result = receipt["result"]
        if result.get("objectKind"):
            return {**result, "objectName": result.get("name"), "numbers": result.get("metrics"),
                    "kind": "factor" if result["objectKind"] == "signal" else result["objectKind"]}
        return result

    async def manual(self, workspace, run_id):
        with self.store.transaction():
            existing = self.existing_chat(workspace, run_id)
        if existing:
            return existing
        summary = await self.read_summary(workspace, run_id)
        if summary.get("state") not in {"completed", "cancelled", "failed", "interrupted"}:
            raise ContractError("invalid_input", t("Wait for the Quant run to finish before requesting analysis."))
        models = await asyncio.to_thread(self.agent.catalogue.list_models)
        with self.store.transaction():
            existing = self.existing_chat(workspace, run_id)
            if existing:
                return existing
            chat_id, admitted = self.create_chat(workspace, run_id, summary, models)
        if admitted:
            self.agent.schedule(chat_id)
        return chat_id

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
                summary = await self.read_summary(workspace, run_id)
            except ContractError as error:
                if error.code not in {"not_found", "target_gone"}:
                    # The chat can still read the named run when the provider is back.
                    log.warning("Quant summary unavailable for %s: %s", run_id, error.code)
                    summary = {"runId": run_id}
            if summary is not None:
                models = await asyncio.to_thread(self.agent.catalogue.list_models)

        admitted = False
        with self.store.transaction():
            if summary is not None and self.store.defaults(workspace)["quantRunAnalysis"]:
                if db.execute("INSERT OR IGNORE INTO quant_review_runs(workspace,run) VALUES (?,?)", (workspace, run_id)).rowcount:
                    chat_id, admitted = self.create_chat(workspace, run_id, summary, models)
            db.execute("INSERT OR REPLACE INTO quant_review_cursor VALUES (?,?)", (workspace, cursor))
        if admitted:
            self.agent.schedule(chat_id)

    def create_chat(self, workspace, run_id, summary, models):
        choices = [m["id"] for m in models if m.get("tools") is not False]
        default = self.store.defaults(workspace)["modelId"]
        model = default if default in choices else next(iter(choices), None)
        title = t("Quant analysis · {name} #{number}", name=summary.get("objectName", ""), number=summary.get("number", run_id))
        facts = {key: summary[key] for key in ("runId", "state", "kind", "runKind", "tested", "heldOutFrom", "numbers", "failure") if key in summary}
        prompt = PROMPT if summary.get("state", "completed") == "completed" else (
            "请用中文解释这次未完成的量化实验。通过 quant.read_run 读取指定运行，说明它停止在哪一步、"
            "已记录的原因、有哪些可用结果，以及用户可以检查什么。缺失的信息请明确说明。只读取历史记录，不启动新实验。"
        )
        text = prompt + "\n\n运行 " + run_id + " · " + title + "\n" + encode(facts)
        if summary.get("state", "completed") == "completed":
            for guide in (RESULT_GUIDES.get(summary.get("kind")), VALIDATION_GUIDES.get(summary.get("runKind"))):
                if guide:
                    text += "\n" + guide
            text += "\n量化指标以本次运行记录为准，列明缺失指标。\n" + STOCK_RESEARCH_GUIDE
        chat_id = self.store.create(workspace, title=title, model=model)["id"]
        self.link_chat(workspace, run_id, chat_id)
        turn = self.store.new_turn(chat_id, workspace, text)
        self.agent.record_user(turn)
        try:
            self.agent.admit(chat_id, workspace)
        except ContractError as error:
            problem = error.to_dict()
            self.store.state(turn["id"], "failed", error=problem)
            self.store.card(chat_id, turn["id"], {"id": "error_" + turn["id"], "type": "error", **problem})
            return chat_id, False
        return chat_id, True
