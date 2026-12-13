"""Additional evidence rules. No stock identifiers, score labels or external lookups."""

import re
from datetime import date, timedelta


def rules(items):
    return [(k, re.compile(pattern)) for k, pattern in items]


DISCLOSURES = rules(
    [
        ("股本变动报表", "翌日披露报表|证券变动月报"),
        ("业绩说明会", "业绩说明会|业绩交流会|业绩发布会"),
        ("对外担保", "提供担保|对外担保|担保进展|担保额度|逾期担保|担保余额|担保情况"),
        ("关联交易", "关联交易|关连交易|关联资金往来|非经营性资金占用"),
        ("风险评估", "风险持续评估|风险评估报告|风险处置预案"),
        ("套期保值", "套期保值|衍生品交易|外汇套保"),
        (
            "治理制度",
            "管理办法|登记备案制度|工作制度|议事规则|管理制度|工作细则|行为规范|章程修正",
        ),
        ("信息更正", "更正公告|补充公告|澄清公告|修订公告"),
        ("工商登记", "工商变更|工商登记|营业执照|变更注册资本|变更住所"),
        ("股本调整", "注销库存股|通知债权人|减少注册资本|股份注销"),
        ("回报方案", "质量回报双提升|提质增效重回报|市值管理制度|市值管理方案"),
        ("募资用途", "募集资金|募投项目|闲置募集"),
        (
            "经营数据",
            "经营情况|经营数据|经营简报|业务数据|业务简报|经营快报|发电量|产量|吞吐量|客运量|保费收入|货运量|开工率",
        ),
        ("股权融资", "配售|发行.{0,10}[ah]股|定向增发|定增|发行股份|发行股票|配股"),
        ("债券融资", "资本债券|债券.{0,15}发行|短融券|超短融|绿色债|金融债|兑付兑息"),
        (
            "上市进程",
            "分拆|港交所上市|递表|上市聆讯|上市申请|挂牌上市|上市辅导|新增股份上市",
        ),
        ("管理层变动", "高管变动|履新|任职资格|获聘|获批出任|获核准担任|卸任|补选董事"),
        ("诉讼仲裁", "撤诉|诉讼和解|再审申请|法院判决|判决书|一审判决"),
        (
            "重大项目",
            "重大项目|项目投运|建成投运|项目建设|项目开工|工程开工|投资.{1,14}项目",
        ),
        ("停复牌", "停牌|复牌"),
        (
            "资产重组",
            "出售.{0,8}(?:附属公司|子公司|股份|股权)|转让.{0,12}股权|入股.{2,}公司",
        ),
        ("会计事项", "资产减值|减值准备|会计政策|会计估计|会计师事务所|会计差错"),
    ]
)
TOPICS = rules(
    [
        ("业绩预告", "预盈|预降|业绩预期"),
        (
            "临床研发",
            "临床试验|临床研究|临床前研究|临床数据|适应症|新药申请|药品注册|药品上市许可|创新药申报",
        ),
        ("技术适配", "适配|兼容性认证|兼容认证|互认证"),
        (
            "产品上线",
            "(?:app|平台|应用|小程序|服务|系统|商城).{0,8}上线|上线.{0,9}(?:app|平台|小程序|系统|商城)|(?:app|会员店)开售",
        ),
        ("合作进展", "战略合作|达成合作|合作伙伴|携手|联合开发|共建|展开合作"),
        (
            "产品发布",
            "预售|首发亮相|新车上市|发布.{0,12}(?:产品|技术|车型|方案|新品|模型|系列)|正式上市销售|正式开售|整车下线|万辆下线|新品上市|全球首发",
        ),
        ("澄清回应", "辟谣|不属实|澄清|并未|不存在.{1,10}情形|否认"),
        (
            "市场综述",
            "财经早餐|期货早餐|早报|晚报|午报|早知道|早参|早盘速递|一周要闻|盘前必读|财经日历|今日要闻|晨报|盘前速览",
        ),
        (
            "基金动态",
            "etf|指数基金|基金经理|公募基金|私募基金|基金调仓|重仓股|基金份额|基金净值|成份股调整|成分股调整",
        ),
        (
            "行情复述",
            "破发|齐低开|高开|低开|涨近|跌近|收涨|收跌|反弹|领涨|领跌|升超|挫超|拉升|冲高回落|跳水|创下新低|涨逾|跌逾",
        ),
        (
            "行业盘点",
            "排行榜|产业链.*梳理|榜单|性价比推荐|机构看好|行业展望|投资主线|行业研究|行业周报",
        ),
        (
            "品牌活动",
            "荣获|获奖|斩获|颁奖|入选|摘得|蝉联|品牌价值|获评|品牌日|赞助商|品牌代言人",
        ),
        (
            "行业会议",
            "论坛|博览会|展览会|研讨会|峰会|开发者大会|产业大会|行业大会|经济工作会议",
        ),
        ("跨境支付", "跨境支付|跨境结算|跨境汇款"),
    ]
)
BACKGROUND = {
    "市场综述",
    "行业盘点",
    "行业会议",
    "品牌活动",
    "基金动态",
    "港股公告索引",
    "股本变动报表",
}
EXTRA = {k for k, _ in DISCLOSURES + TOPICS} | BACKGROUND


def refine(t, kind, old):
    if old not in ("未分类资讯", "其他公告"):
        return old
    for k, rx in DISCLOSURES:
        if rx.search(t):
            return k
    if kind == "公告":
        return "港股公告索引" if re.search(r"h股(?:市场)?公告|港股公告", t) else old
    for k, rx in TOPICS:
        if rx.search(t):
            return k
    return old


def trade_date(title, day):
    m = re.search(
        r"(?:\(|（)(\d{1,2})-(\d{1,2})(?:\)|）)|(\d{1,2})月(\d{1,2})日", title
    )
    if not m:
        return day if "今日" in title else None
    dt = date.fromisoformat(day)
    for d in (dt, dt - timedelta(days=1)):
        if (int(m[1] or m[3]), int(m[2] or m[4])) == (d.month, d.day):
            return d.isoformat()
    return "unknown"


def block(x, y, shared):
    # Do not infer a previous trading day from an afternoon or a second closing price.
    early, late = sorted((x, y), key=lambda a: a["published"])
    days = [z["day"] for z in (early, late)]
    a, b = [trade_date(z["title"], z["day"]) for z in (early, late)]
    if "unknown" in (a, b) or (a and b and a != b):
        return ""
    if (days[0] == days[1]) and not shared:
        return ""
    if days[0] == days[1]:
        if (a or b) and (a or b) != days[0] and not (a and b):
            return ""
        return "同日大宗成交数值一致" if shared else ""
    if "金额" not in shared:
        return ""
    if a and a == b:
        return "明示交易日和金额一致"
    if b or a != days[0] or late["published"] - early["published"] > 18 * 3600000:
        return ""
    hour = lambda z: (z["published"] // 3600000 + 8) % 24
    if (
        hour(early) >= 15
        and hour(late) < 12
        and "股数" in late["info"]["amounts"]
        and not re.search("今日|今天|当日", late["title"])
    ):
        return "前日收盘后明示交易日、次日上午同额报道（推断）"
    return ""


def grab(pattern, t):
    m = re.search(pattern, t)
    return m[1] if m else ""


def special(x, y):
    # None delegates to older comparison; empty string is a veto.
    a, b = x["info"], y["info"]
    t = a["type"]
    p, q = a["stem"], b["stem"]
    same = x["day"] == y["day"]
    hours = abs(x["published"] - y["published"]) / 3600000
    for k in ("year", "direction", "board"):
        f, g = a["attrs"].get(k), b["attrs"].get(k)
        if f and g and f != g:
            return ""
    if t == "股东会":
        meetings = [
            grab(r"(20\d\d年第[一二三四五六七八九十\d]+次(?:临时)?股东(?:大)?会)", s)
            for s in (p, q)
        ]
        if (
            meetings[0]
            and meetings[0] == meetings[1]
            and all(
                re.search("决议|议案.*通过|落幕", s)
                and not re.search("未通过|否决|取消|更正|延期|通知|律师|法律意见", s)
                for s in (p, q)
            )
        ):
            return "同年同次股东会决议"
        return ""
    if t == "债券融资" and any(re.search("下修|向下修正", s) for s in (p, q)):
        names = [
            grab(r"([\u4e00-\u9fff]{1,2}\d{2}转债)", s).lstrip("修正") for s in (p, q)
        ]
        if (
            same
            and names[0]
            and names[0] == names[1]
            and all(
                re.search("拟.{0,2}(?:下修|向下修正)", s)
                and "转股价" in s
                and not re.search("不下修|不向下|终止", s)
                for s in (p, q)
            )
        ):
            return "同日同一转债拟下修转股价"
        return ""
    if (
        t == "技术适配"
        and hours <= 24
        and a["stage"] in ("披露", "完成")
        and b["stage"] in ("披露", "完成")
    ):

        def platform(s):
            return grab(r"([a-z]{2,}\d{1,5}[a-z]?|risc(?:-?v)?)", s).replace(
                "risc-v", "risc"
            )

        token = platform(p)
        if token and token == platform(q):
            if same and min(len(p), len(q)) >= 9 and (p in q or q in p):
                return "同日同平台适配标题包含"
            partners = [
                grab(r"与([\u4e00-\u9fff]{3,10}?)(?:完成|在|联合|达成)", s)
                for s in (p, q)
            ]
            if (
                partners[0]
                and partners[0] == partners[1]
                and "适配" in p
                and "适配" in q
            ):
                return "适配平台与合作方一致"
        return ""
    if t == "产品上线":
        if not all(
            re.search(r"(?:会员店app|自家app|官方app|自营app)", s) for s in (p, q)
        ):
            return ""
        if (
            hours <= 16
            and all(
                "app" in s and "上线" in s and re.search("首日|新人|首次|正式上线", s)
                for s in (p, q)
            )
            and all(re.search("会员店|开售|满减|促销|优惠券", s) for s in (p, q))
        ):
            names = [grab(r"([a-z0-9]+)app", s) for s in (p, q)]
            if names[0] == names[1] and a["stage"] == b["stage"] == "披露":
                return "相邻时段自营应用上线促销"
        return ""
    if (
        t == "产品进展"
        and same
        and a["attrs"]["model"]
        and a["attrs"]["model"] == b["attrs"]["model"]
        and all("曝光" in s and re.search("路测|谍照", s) for s in (p, q))
        and {a["stage"], b["stage"]} <= {"计划", "披露"}
    ):
        model = a["attrs"]["model"]
        if p.split(model)[0][-3:] == q.split(model)[0][-3:]:
            return "同日同款车型路测曝光"
    if t == "管理层变动" and same:
        counts = [
            grab(r"新增(\d+)位副总(?:裁|经理)", s)
            or (
                "2"
                if re.search(r"[\u4e00-\u9fff]{4,7}同日获批副总(?:裁|经理)", s)
                and "、" in z["title"]
                else ""
            )
            for s, z in [(p, x), (q, y)]
        ]
        if (
            counts[0]
            and counts[0] == counts[1]
            and ("新增" in p or "新增" in q)
            and all(
                not re.search("辞|卸任|否认|拟|传闻|未获批|不予|取消", s)
                for s in (p, q)
            )
        ):
            return "同日新增副总人数一致"
    return None
