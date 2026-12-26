"""Turn-local postprocessing. No background calls, state sharing or additional model."""

import logging
import re

from .answer_guard.review import review
from .report_view import financial_report

log = logging.getLogger(__name__)


def report_question(text):
    """A reporting year is not an as-of time. Keep point-in-time requests on the native path."""
    return bool(
        re.search(
            r"(?:20\d\d年)?(?:半年报|年报|中报|一季报|三季报|前三季|第[一二三四]季度|单季|财报)",
            text,
        )
        and not re.search(
            r"当时|截至|截止|历史|以前|回测|当年|当日已知|之前|去年|前年|上月|上周|昨天|昨日|20\d\d[-/]|20\d\d年\d+月",
            text,
        )
    )


async def load_report(e):
    # Only enrich when the stock research plan actually needs a filing.
    e.report = await financial_report(e, integrated=True, fill="await")
    detail = e.report.get("财报拆解")
    if detail:
        e.b["财报拆解"] = detail
        e.context["基本面"] = "财报摘要与标准报表已核对，单季、累计和近四季分列"
    elif e.report.get("提示"):
        e.context["基本面"] = e.report["提示"]


def review_answer(q, e, text):
    try:
        # Strip the verified instrument, never numbers from the financial question.
        prompt = re.sub(
            r"(?<!\d)" + re.escape(e.symbol) + r"(?!\w)", "", q, flags=re.ASCII | re.I
        ).strip(" ，,：:")
        if re.search(r"(?<!\d)\d{6}(?:\.(?:SH|SZ|BJ))?(?!\d)", prompt, re.I):
            return text, dict(status="needs_review", reason="无法唯一确认证券")
        base = e.b
        if base["monitor"].get("label") == "盘中最新价" and "收盘价" in text + prompt:
            return text, dict(status="needs_review", reason="盘中报价不能代替收盘价")
        result = review(prompt, base, e.extra, e.report, text)
        return result.pop("text"), result
    except Exception as exc:
        log.warning("Stock answer review unavailable (%s)", type(exc).__name__)
        return text, dict(status="incomplete")


def short_field(q):
    if not re.search(r"只(?:填|输出|回答|写|返回)|仅(?:填|输出|回答|写|返回)", q):
        return
    if re.search("归母净利润|经营净现金|营收", q):
        return "finance"
    if re.search("主力净额", q):
        return "M"
    if re.search("收盘价|昨收价|当日涨跌幅", q):
        return "day"


def daily_source_issue(q, e):
    """The shared feed may fail over. A provider explicitly named for one amount is binding."""
    names = set(re.findall(r"新浪|东方财富|东财|腾讯|同花顺|扶摇", q.replace("东财", "东方财富")))
    if not names:
        return
    if len(names) != 1 or re.search(r"不要用|不用|排除|别用|不要取|不采信", q):
        return "资金来源存在多个选项或排除条件，无法核定单一口径。"
    name = names.pop()
    page = e.sections.get("daily", {})
    source = page.get("source") or ""
    providers = {row.get("provider") or source for row in page.get("rows", [])}
    if not source.startswith(name) or not providers or any(not p.startswith(name) for p in providers):
        return f"未取得可核验的{name}日资金序列，不使用其他来源的金额替代。"


async def short_answer(q, e, field, ask):
    """Narrow single-value questions use the actual reported periods, not a synthesized narrative."""
    # An ordinal refers to a dated series. Verify its end against a real quote,
    # including on non-trading days. Never substitute Friday for a "today" request.
    dated = field == "M" and "倒数" in q and not re.search("今日|今天|最新|实时", q)
    await e.load([field, "day"] if dated else [field])
    if field == "finance":
        if not e.report:
            return
        f = e.report["年初累计"]
        end = f["periodEnd"]
        if any(y != end[:4] for y in re.findall(r"(20\d\d)年", q)):
            return
        data = dict(e.report)
        if "Q" in data and not end.endswith("03-31"):
            data["前一季累计截至"] = (
                end[:4] + {"06-30": "-03-31", "09-30": "-06-30", "12-31": "-09-30"}[end[5:]]
            )
    elif field == "M":
        if issue := daily_source_issue(q, e):
            return dict(text=issue, mode="单项核对", plan={}, facts={}, source_issue=issue)
        if "M" not in e.extra:
            return
        data = e.extra["M"]
    else:
        data = e.b["monitor"]
        if not data.get("close") or (data.get("label") != "收盘" and "收盘价" in q):
            return
    result = await ask(
        "field",
        '请仅从证据取用户点名的字段、报告期或第几个有记录日。profit 为归母净利润，cash 为经营净现金，revenue 为营收，财报单位亿元。prev 为昨收，close 为当前报价。严格按用户格式，不猜测。缺少对应证据时 answer 留空。返回 JSON {"answer":"短答"}。',
        dict(问题=q, 代码=e.symbol, 证据=data),
    )
    text = result.get("answer")
    if isinstance(text, str) and text.strip() and len(text) <= 180:
        return dict(text=text.strip(), mode="单项核对", plan={}, facts={field: data})
