"""Deterministic, source-preserving event layer. No price forecasts or trading action."""

from datetime import datetime, timedelta, timezone

DAY=86400000
def date(t):
    return datetime.fromtimestamp(t/1000,timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")

import math
import re
import unicodedata
from collections import defaultdict
from functools import lru_cache

from .intel_canonical import category, match
from .intel_specific import BACKGROUND, EXTRA, block, refine, special


def compact(t):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", t)).lower()


def search(p, t):
    return re.search(p, t) is not None


def find(p, t):
    m = re.search(p, t)
    return m[1] if m else ""


RULES = [
    ("业绩预告", "业绩预告|业绩快报|预增|预减|预亏|预计.*净利"),
    (
        "研报观点",
        "增持.{0,3}评级|评级|目标价|维持.{0,6}买入|研报|给予.{0,7}增持|推荐评级",
    ),
    ("异常波动", "异常波动|异动公告"),
    ("监管风险", "被罚|立案|处罚|问询函|警示函|纪律处分|监管函|退市风险|被调查"),
    ("诉讼仲裁", "诉讼|仲裁|起诉|被执行|司法冻结"),
    ("政府补助", "政府补助|税收(?:政策)?补贴|政府补贴"),
    ("产销数据", "销量|产销快报|销售简报"),
    ("债券融资", "转债|融资券|中期票据|公司债|可转债|发行.*债券"),
    ("股东变动", "十大流通股东|十大股东|股东户数|股东人数|筹码|持股比例"),
    ("现金分红", "分红|权益分派|派发现金|派现|每股派|10派|利润分配"),
    ("回购", "回购"),
    ("股东减持", "减持"),
    ("股东增持", "增持"),
    ("股份捐赠", "捐赠|捐出"),
    ("股权激励", "股权激励|员工持股|限制性股票|股票期权"),
    ("质押解禁", "质押|解押|解禁|限售股"),
    ("资产重组", "重组|收购|并购|吸收合并|资产出售|购买资产|股权转让"),
    ("订单合同", "中标|签署|签约|签订|订单|合同|大单落地"),
    ("管理层变动", "离任|离职|辞去|辞任|辞职|退休|聘任|换届"),
    ("专利", "专利申请|专利授权|获得专利"),
    ("公司投资", "成立|设立|投资建设|对外投资|注册资本|增资"),
    (
        "正式财报",
        "季度报告|季度报表|半年度报告|年度报告|中期报告|三季报|半年报|年报|一季报",
    ),
    ("业绩数据", "净利润|净利|营收|营业收入|盈利|亏损|扭亏|扣非"),
    ("股东会", "股东会|股东大会"),
    ("公司治理", "董事会|监事会|独立董事|内部控制|审计委员会|公司章程"),
    (
        "政策监管",
        "人民银行|央行|发改委|财政部|国务院|工信部|证监会|新规|征求意见|监管总局",
    ),
    ("大宗交易", "大宗交易"),
    ("龙虎榜", "龙虎榜"),
    (
        "市场资金",
        "主力资金|资金净流|净买入|净卖出|融资余额|融资买入|融券|北向资金|南向资金",
    ),
    ("涨跌停", "涨停|跌停|连板"),
    ("成交异动", "成交额|成交量|换手率|放量"),
    (
        "行情复述",
        "股价|盘中|异动|涨超|跌超|创.*新高|上涨|下跌|涨幅|跌幅|[涨跌]\\d|走强|走低",
    ),
    ("产品进展", "交付|谍照|投产|获批|专利|新品|研发|曝光|量产|发布会|发布新"),
    ("互动答复", "互动|投资者关系|回应|回复|答复|调研|董秘"),
]
RULES = [(k, re.compile(p)) for k, p in RULES]
TAPE = {"大宗交易", "龙虎榜", "市场资金", "交易异动", "涨跌停", "成交异动", "行情复述"}
IMPORTANT = {
    "业绩预告",
    "监管风险",
    "诉讼仲裁",
    "正式财报",
    "异常波动",
    "资产重组",
    "股东减持",
    "股东增持",
    "订单合同",
    "现金分红",
    "回购",
    "管理层变动",
}


def classify(t, kind):
    if kind == "政策":
        return "政策监管"
    if kind == "公告" and search(
        r"法律意见|核查意见|保荐|见证意见|审计报告|独立财务顾问|专项说明|鉴证报告", t
    ):
        return "配套文件"
    if search(r"央行.*(购金|增持黄金|增持.*月)|全球央行", t):
        return "宏观动态"
    if search(r"美国务院|乌克兰央行|欧洲央行|日本央行", t):
        return "海外动态"
    if search(
        r"(?:央行|人民银行|发改委|财政部|国务院|工信部|证监会).*(跨境支付|发布|印发|征求|试点|新规|修订|出台|降准|降息)",
        t,
    ):
        return "政策监管"

    if search("限制性股票|股权激励|股票期权|员工持股计划", t) and not search(
        "回购.{0,16}用于员工持股", t
    ):
        return "股权激励"
    if search("聘任证券事务代表|证券事务代表离任", t):
        return "公司治理"
    if search(r"etf.*(?:增持|减持)", t):
        return "基金持仓"
    if search(r"副总(?:经理|裁).*?获批|获批副总|新增.{0,4}副总", t):
        return "管理层变动"
    if search(r"目标是|目标为|力争|规划目标", t):
        return "经营目标"
    if search(
        r"维持.{0,15}增持|上调.{0,12}增持|增持评级|评级为增持|给予.{0,10}增持", t
    ):
        return "研报观点"
    if search(r"关于.*?前十大.*?股东|回购.*?前十名|回购.*?股东.*?情况", t):
        return "配套文件"
    for k, rx in RULES:
        if rx.search(t):
            if k == "正式财报" and kind != "公告":
                return "业绩数据"
            return k
    return "其他公告" if kind == "公告" else "未分类资讯"


def phase(t):
    if search("逼近|临近|接近|濒临|冲击|直逼|靠近", t) and search("涨停|跌停", t):
        return "接近"
    if search("打开涨停|打开跌停|炸板|开板", t):
        return "开板"
    if search("将注销|拟注销", t):
        return "拟注销"
    if search("已注销|注销完成|全部注销|注销股份", t):
        return "注销"
    if search("不属实|不存在|澄清|辟谣|并未|未签|未中标|不涉及|否认|暂无", t):
        return "否认"
    for k, p in [
        ("更正", "修订|更正|补充说明|变更|延期"),
        ("终止", "失败|不再|终止|取消|撤销|未通过"),
        ("否认", "不属实|不存在|澄清|辟谣|并未|未签|未中标|不涉及|否认"),
        ("完成", "完成|实施完毕|届满|已实施|已签署|已获批"),
        ("进展", "进展|累计|已回购|已增持|首次实施"),
        ("计划", "(?<![虚模])拟|计划|预计|将于|意向|预案|有望"),
    ]:
        if search(p, t):
            return k
    return "披露"


def level(typ, kind, direct, t, stage):
    if not direct and kind != "政策":
        return ("背景", "标题未明确点名，不能直接归因")
    if kind == "政策":
        return ("重点", "主管部门原文，适用范围待核对")
    if typ in BACKGROUND:
        return ("背景", "目录、综述或一般动态，不作事件归因")
    if typ in TAPE:
        return ("行情", "描述交易结果，不作为消息原因")
    if kind == "公告" and (typ in IMPORTANT or stage in ("更正", "终止", "否认")):
        return ("重点", "公司公告，优先核对原文与进展")
    if typ in ("研报观点", "配套文件", "未分类资讯", "其他公告") or search(
        "有望|或将|传闻|据传|疑似|猜测", t
    ):
        return ("背景", "观点或信息不足")
    return ("关注", "可查证的线索，尚未核实因果")


def fields(t):
    # Compare like units only. Financial period and metric are separate.
    values = {}
    price = re.search(
        r"(每10股|每股|10股|10)(?:派发现金红利|派现金红利|派现|派发|派|红利|分红)?(\d+(?:\.\d+)?)元",
        t,
    )
    if price:
        values["每股派现"] = round(float(price[2]) / (10 if "10" in price[1] else 1), 5)
    for key, pat in [
        ("金额", r"(\d+(?:\.\d+)?)(亿|万)元"),
        ("股数", r"(\d+(?:\.\d+)?)(亿|万)股"),
    ]:
        matches = re.findall(pat, t)
        if key == "金额" and len(matches) > 1 and "大宗交易" in t:
            total = re.findall(
                r"(?:合计|总成交金额|总成交额)(\d+(?:\.\d+)?)(亿|万)元", t
            )
            if len(total) == 1:
                matches = total
        if len(matches) == 1:
            values[key] = float(matches[0][0]) * (1e8 if matches[0][1] == "亿" else 1e4)
    if "金额" not in values:
        money = re.findall(r"(\d+(?:\.\d+)?)亿(?!元|股)", t)
        if len(money) == 1:
            values["金额"] = float(money[0]) * 1e8
    if "股数" not in values:
        shares = re.findall(r"(?<![.\d])(\d{4,})股", t)
        if len(shares) == 1:
            values["股数"] = int(shares[0])
    return values


def describe(card):
    subject = card["subject"]
    title = card["title"]
    direct = any(x["direct"] for x in card["evidence"])
    name=next((x["name"] for x in card["evidence"] if x.get("name")),"")
    return feature(subject, title, card["kind"], direct, name)


@lru_cache(maxsize=32000)
def feature(subject, title, kind, direct, name=""):
    t = compact(title).replace(",", "")
    typ = category(t, refine(t, kind, classify(t, kind)))
    if (
        typ == "资产重组"
        and search("重组.{0,16}(疫苗|蛋白|抗体|注射液)", t)
        and not search("资产重组|重组预案|并购|收购", t)
    ):
        typ = "临床研发" if search("临床|注册|试验", t) else "产品进展"
    if typ in ("港股公告索引", "未分类资讯", "其他公告") and "翌日披露表格" in t:
        typ = "股本变动报表"
    if typ == "行业会议" and "中央经济工作会议" in t:
        typ = "宏观动态"
    stage = (
        ("征求意见" if "征求意见" in t else "已发布") if kind == "政策" else phase(t)
    )
    if typ in ("澄清回应", "未分类资讯", "其他公告") and "担保逾期" in t:
        typ = "对外担保"
    if typ == "对外担保" and search(
        "无逾期担保|无对外担保逾期|不存在.{0,10}(担保逾期|逾期担保)", t
    ):
        stage = "无逾期"
    priority, reason = level(typ, kind, direct, t, stage)
    name = compact(name)
    stem = t.replace(name, "") if name else t
    stem = re.sub(
        r"\(?\d{6}(?:\.(?:sh|sz|bj))?\)?|\d{1,2}月\d{1,2}日|\(\d\d-\d\d\)", "", stem
    )
    period = find(
        r"(前三季度|前3季度|第三季度|三季度|一季度|上半年|半年报|中期|全年|年度)", t
    )
    metric = find(r"(净利润|净利|营收|营业收入|亏损)", t)
    if metric in ("净利", "亏损"):
        metric = "净利润"
    if metric == "营业收入":
        metric = "营收"
    dirn = (
        "负"
        if search("减少|下降|下滑|亏损|下跌|跌停|净流出", t)
        else "正"
        if search("增长|上升|上涨|涨停|净流入", t)
        else ""
    )
    attrs = dict(
        cumulative="累计" in t,
        period=period,
        metric=metric,
        direction=dirn,
        board=find(r"(\d+)(?:个涨停板|连板)", t),
        year=find(r"(20\d\d)年", t),
        role=find(r"(副总经理|副总裁|董事长|董事会秘书|总经理|财务总监)", t),
        action=find(r"(退休|辞去|离职|聘任)", t),
        model=find(r"([\u4e00-\u9fff][a-z]?\d{1,2})(?:现身|谍照|开启|曝光)", t),
    )
    if attrs["period"] == "三季度" and search("第三季度|单季", t):
        attrs["period"] = "第三季度"
    if search("前三季|年初至", t):
        attrs["period"] = "前三季度"
    if typ == "涨跌停" and name:
        after = t.partition(name)[-1]
        attrs["confirmed"] = bool(
            re.match(
                r"(?:\(\d{6}(?:\.s[hz])?\))?[^，,、。！；：]{0,10}?(?:涨停|跌停|连板)",
                after,
            )
        )
    if typ == "质押解禁":
        attrs["actionPledge"] = (
            "解押"
            if search("解除质押|解押|解除部分质押", t)
            else "质押"
            if "质押" in t
            else "解禁"
        )
        attrs["holder"] = (
            "控制人" if search("实控人|实际控制人|控股股东", t) else "不详"
        )
    if typ == "债券融资":
        attrs["bond"] = find(
            r"(超短期融资券|短期融资券|融资券|中期票据|可转债|公司债|债券)", t
        )
        attrs["coupon"] = find(r"(?:利率|票息)(\d+(?:\.\d+)?%)", t)
        attrs["tranche"] = find(r"第([零一二三四五六七八九十0-9]+)期", t)
    if typ == "产销数据":
        attrs["units"] = find(r"(\d+(?:\.\d+)?万辆)", t)
        attrs["month"] = find(r"(前?\d+个?月)销量", t)
    if typ in ("管理层变动", "股东减持", "股东增持"):
        attrs["actor"] = find(
            r"(?:副总经理|董事长|总经理|董事会秘书|财务总监)([\u4e00-\u9fff]{2,4}?)(?:因|辞|退休|离任|增持|减持)",
            stem,
        )
    if attrs.get("actor") in ("退休", "辞职", "离任", "辞去"):
        attrs["actor"] = ""
    attrs["roleAction"] = (
        "离任" if search("辞去|离任|退休|辞职|辞任|离职", t) else attrs["action"]
    )
    for word, repl in [
        ("股票交易异常波动", "异动"),
        ("交易异常波动", "异动"),
        ("派发现金红利", "分红"),
        ("股权登记日", "登记日"),
        ("零部件", "部件"),
        ("汽车部件", "部件"),
        ("突破", "超过"),
        ("将实施", "实施"),
        ("盘中", ""),
        ("今日", ""),
        ("累计", ""),
        ("公司", ""),
    ]:
        stem = stem.replace(word, repl)
    stem = re.sub(r"[^a-z0-9\u4e00-\u9fff%.+\-]", "", stem)
    if (
        not direct
        and kind == "新闻"
        and typ not in ("政策监管", "宏观动态", "海外动态")
    ):
        reason = "源内关联，待核实主体"
    return dict(
        type=typ,
        stage=stage,
        priority=priority,
        reason=reason,
        direct=direct,
        amounts=fields(t)
        if typ
        in (
            "政府补助",
            "质押解禁",
            "债券融资",
            "股东增持",
            "股东减持",
            "回购",
            "现金分红",
            "大宗交易",
            "股份捐赠",
            "订单合同",
            "市场资金",
            "成交异动",
        )
        else {},
        attrs=attrs,
        stem=stem,
    )


def compatible(x, y):
    a, b = x["info"], y["info"]
    t = a["type"]
    if (
        x["subject"] != y["subject"]
        or x["kind"] != "新闻"
        or y["kind"] != "新闻"
        or t != b["type"]
        or not (a["direct"] and b["direct"])
    ):
        return ""
    if abs(x["published"] - y["published"]) > 36 * 3600000:
        return ""
    p, q = a["stem"], b["stem"]
    if x["title"] == y["title"] and x["day"] == y["day"]:
        return "同标题同日"
    if t == "临床研发" and "疫苗" in p and "疫苗" in q:

        def trial(item):
            line = compact(item["title"]).replace(
                compact(next((e["name"] for e in item["evidence"] if e.get("name")),"")), ""
            )
            line = re.sub(
                r"^\(\d{6}(?:\.s[hz])?\)|[“”:、]|^自研", "", line
            ).removeprefix("自研")
            line = re.sub(
                "获批临床试验|获得临床试验批准|获临床试验批准", "获准临床", line
            )
            return re.sub(
                r"(?:启动|进入)([iv/0-9]+期)临床(?:试验)?", r"进入\1临床", line
            )

        if trial(x) == trial(y) and x["day"] == y["day"] and a["stage"] == b["stage"]:
            return "同日疫苗名称、试验阶段和动作一致"
        return ""
    if t == "回购":

        def limits(z):
            bounds = re.search(
                r"(\d+(?:\.\d+)?)(亿|万)?(?:元|港元)?(?:至|到|[-—~])(\d+(?:\.\d+)?)(亿|万)(元|港元|股)",
                compact(z["title"]).replace(",", ""),
            )
            if bounds:
                factor = {"亿": 100000000, "万": 10000}
                return (
                    round(float(bounds[1]) * factor[bounds[2] or bounds[4]], 2),
                    round(float(bounds[3]) * factor[bounds[4]], 2),
                    bounds[5],
                )

        left, right = limits(x), limits(y)
        if left != right and (left or right):
            return ""
    equivalent = match(x, y)
    if equivalent is not None:
        return equivalent
    specific = (
        special(x, y)
        if t in ("股东会", "债券融资", "产品上线", "技术适配", "产品进展", "管理层变动")
        else None
    )
    if specific is not None:
        return specific
    if t in EXTRA and t not in (
        "诉讼仲裁",
        "行情复述",
        "管理层变动",
        "资产重组",
        "业绩预告",
        "债券融资",
    ):
        return ""
    if t in (
        "专利",
        "配套文件",
        "政策监管",
        "未分类资讯",
        "公司治理",
        "股东会",
        "互动答复",
        "其他公告",
    ):
        return ""
    if a["stage"] != b["stage"] and (
        t not in ("股份捐赠", "现金分红")
        or {a["stage"], b["stage"]} != {"计划", "披露"}
    ):
        return ""
    aa, bb = a["attrs"], b["attrs"]
    for k in (
        "period",
        "metric",
        "direction",
        "board",
        "year",
        "role",
        "roleAction",
        "model",
    ):
        if aa[k] and bb[k] and aa[k] != bb[k]:
            return ""
    if aa.get("actor") and bb.get("actor") and aa["actor"] != bb["actor"]:
        return ""
    if t == "业绩数据" and x["day"] == y["day"] and a["stage"] == "披露":
        reports = [
            find(
                r"(?:发布|披露)(?:20\d\d年)?(一季报|三季报|年度报告|半年报|年报|中报)",
                s,
            )
            for s in (p, q)
        ]
        if (
            reports[0]
            and reports[0] == reports[1]
            and not (aa["metric"] and bb["metric"])
            and all(
                not search("预测|前瞻|解读|点评|更正|预告|预约|预计|将发布|将披露", s)
                for s in (p, q)
            )
        ):
            return "同日同报告期正式发布"
    if t == "诉讼仲裁" and ("撤诉" in p) != ("撤诉" in q):
        return ""
    if t == "涨跌停" and not (aa.get("confirmed") and bb.get("confirmed")):
        return ""
    if (
        t == "政府补助"
        and all(search("海外税收(?:政策)?补贴", s) for s in (p, q))
        and x["day"] == y["day"]
    ):
        if (
            a["amounts"].get("金额")
            and b["amounts"].get("金额")
            and a["amounts"]["金额"] != b["amounts"]["金额"]
        ):
            return ""
        return "同日海外税收补贴"
    if (
        t == "产销数据"
        and aa.get("month")
        and aa.get("units")
        and aa["units"] == bb["units"]
        and aa["month"] == bb["month"]
        and x["day"] == y["day"]
    ):
        return "统计周期与销量一致"
    if t == "回购" and (
        aa["cumulative"] != bb["cumulative"]
        or ("注销" in p) != ("注销" in q)
        or ("首次" in p) != ("首次" in q)
    ):
        return ""
    if t in ("股东增持", "股东减持", "管理层变动") and x["day"] != y["day"]:
        return ""
    if t == "行情复述" and x["day"] == y["day"] and p == q and len(p) >= 6:
        return "同日同指标"
    if t == "经营目标" and p == q and len(p) > 10:
        return "同一经营目标"
    amounts = a["amounts"].keys() & b["amounts"].keys()
    for k in amounts:
        if not math.isclose(
            a["amounts"][k],
            b["amounts"][k],
            rel_tol=0 if k in ("每股派现", "股数") else 0.001,
        ):
            return ""
    same = x["day"] == y["day"]
    if t == "大宗交易":
        return block(x, y, amounts)
    if t in TAPE and not same:
        return ""
    if t == "质押解禁":
        if aa["actionPledge"] != bb["actionPledge"]:
            return ""
        if (
            same
            and "股数" in amounts
            and aa["holder"] == bb["holder"] == "控制人"
            and aa["actionPledge"] != "解禁"
        ):
            return "同日控制人、股数与质押方向相符"
    if t == "债券融资" and same and aa.get("bond") and aa["bond"] == bb["bond"]:
        if (
            aa["tranche"] != bb["tranche"]
            or ("绿色" in p) != ("绿色" in q)
            or aa["coupon"]
            and bb["coupon"]
            and aa["coupon"] != bb["coupon"]
        ):
            return ""
        if "金额" in amounts and "发行" in p and "发行" in q:
            return "发行品种、阶段和金额相符"
        if a["stage"] == "否认" and p.replace("回应投资者", "") == q.replace(
            "回应投资者", ""
        ):
            return "同一融资事项的否认"
    if t == "龙虎榜" and same and "数据" in p and "数据" in q:
        return "同日龙虎榜数据"
    if t == "回购" and same and "股数" in amounts:
        if any(
            re.search(rx, p) is not None and re.search(ry, q) is not None
            for rx, ry in [("a股", "h股"), ("h股", "a股")]
        ):
            return ""
        if a["stage"] == b["stage"] and "回购" in p and "回购" in q:
            return "同日回购股数和阶段相符"
    if t == "回购" and a["stage"] == "注销" and amounts:
        return "注销金额或数量相符"
    if t == "异常波动" and same and all("公告" in s for s in (p, q)):
        return "同日异动公告"
    if (
        t == "涨跌停"
        and same
        and aa["board"] == bb["board"]
        and (aa["board"] or "涨停" in p and "涨停" in q or "跌停" in p and "跌停" in q)
    ):
        return "同日价格事件"
    if (
        t == "管理层变动"
        and same
        and aa["role"]
        and aa["role"] == bb["role"]
        and aa["roleAction"] == bb["roleAction"] == "离任"
    ):
        unique = aa["role"] in ("董事长", "财务总监", "董事会秘书", "总经理")
        if (
            unique
            or (aa.get("actor") and aa["actor"] in q)
            or (bb.get("actor") and bb["actor"] in p)
        ):
            return "同日同职务离任"
    if (
        t == "业绩数据"
        and aa["period"] == bb["period"]
        and aa["period"]
        and aa["metric"] == bb["metric"]
        and aa["metric"]
    ):
        pct = find(r"(\d+(?:\.\d+)?)%", p)
        if pct and pct == find(r"(\d+(?:\.\d+)?)%", q):
            return "同财报期、指标及变动比例"
    if (
        t == "现金分红"
        and all(
            "分红" in s
            and "到账" in s
            and not re.search(r"\d|未到账|延期|今天|今日", s)
            for s in (p, q)
        )
        and abs(x["published"] - y["published"]) <= 16 * 3600000
    ):
        return "相邻时段分红到账时间简讯"
    if t == "现金分红" and amounts:
        return "分红金额或每股派现一致"
    if t == "股份捐赠" and (amounts or ("教育基金" in p and "教育基金" in q)):
        return "捐赠数量或用途一致"
    if t == "产品进展" and aa["model"] and aa["model"] == bb["model"] and same:
        return "同型号进展"
    if t == "业绩数据" and (
        not aa["period"]
        or aa["period"] != bb["period"]
        or not aa["metric"]
        or aa["metric"] != bb["metric"]
    ):
        return ""

    def grams(s):
        return {s[i : i + 2] for i in range(len(s) - 1)}

    l, r = grams(p), grams(q)
    sim = 2 * len(l & r) / max(len(l) + len(r), 1)
    if len(l & r) >= 6 and sim >= 0.78:
        return "同类事件关键词重合"
    if t == "回购" and amounts and sim >= 0.60:
        return "回购数量及用途重合"
    return ""


@lru_cache(maxsize=32000)
def event_day(stamp):
    return date(stamp)[:10]


def group(items):
    # V2.1 evidence remains intact. No transitive chain merges across incompatible facts.
    buckets = defaultdict(list)
    out = []
    for card in sorted(items, key=lambda card: -card["published"]):
        item = {**card, "info": describe(card), "day": date(card["published"])[:10]}
        index = item["subject"], item["info"]["type"]
        if item["kind"] == "新闻" and item["info"]["direct"]:
            best = None
            score = -1
            for g in buckets[index]:
                if g["first"] - item["published"] > 36 * 3600000:
                    break
                matches = [compatible(item, other) for other in g["items"]]
                if all(matches):
                    overlap = sum(
                        len(
                            item["info"]["amounts"].keys()
                            & old["info"]["amounts"].keys()
                        )
                        for old in g["items"]
                    )
                    if overlap > score:
                        best = (g, matches[0])
                        score = overlap
            if best:
                g, reason = best
                g["items"].append(item)
                g["why"].append(reason)
                continue
        unit = dict(first=item["published"], items=[item], why=[])
        out.append(unit)
        if item["kind"] == "新闻" and item["info"]["direct"]:
            buckets[index].insert(0, unit)
    return out


def at(v, symbol, lookback=DAY, related=False):
    return group(v.events(symbol, lookback, include_related=related))
