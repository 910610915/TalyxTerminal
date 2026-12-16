"""Conservative reusable headline equivalences, without entity-specific tables."""

import re
from difflib import SequenceMatcher
from functools import lru_cache

from .intel_specific import grab


def category(t, old):
    if re.search("股权无偿划转|无偿划转.*股", t):
        return "股权划转"
    if re.search(r"(聘任|委任|获任|出任|担任).{0,12}(董事会秘书|董秘)", t) and old in (
        "互动答复",
        "公司治理",
        "未分类资讯",
    ):
        return "管理层变动"
    if re.search(r"预计.{0,15}(?:亏损|盈利|净亏)", t) and old == "业绩数据":
        return "业绩预告"
    if re.search("esg.{0,8}[abc]{1,3}级|esg.{0,8}评级", t):
        return "ESG评级"
    if old not in ("未分类资讯", "其他公告"):
        return old
    for k, v in MORE:
        if v.search(t):
            return k
    return old


MORE = [
    (k, re.compile(v))
    for k, v in [
        (
            "监管风险",
            "责令改正|责令整改|行政监管措施|监管警示|警告处分|通报批评|涉嫌违规|行政监管决定",
        ),
        ("诉讼仲裁", "涉诉|涉案金额|应诉|被诉|判决生效"),
        ("业务故障", "崩了|宕机|系统故障|系统异常|服务中断|无法加载"),
        ("医保目录", "医保目录|医保谈判|纳入医保"),
        ("合作进展", "框架协议|合作协议|战略协议|合作备忘录"),
        ("重大项目", "启动.{1,16}项目|项目启动|项目投用|投入运行|开工建设|项目落地"),
        ("股本调整", "减资至|减资公告|资本公积转增"),
        ("临床研发", "药品上市|新药上市|临床获准|药物上市|获药物|药品获准"),
        ("公司投资", "引入战投|战略投资者|合资企业|控股子公司投资|投资设厂"),
        ("上市进程", "上市辅导|赴港ipo|赴港上市|递交上市|提交上市|上市备案"),
        ("产品上线", "上线.{1,20}业务|正式上线|上线运营|发布上线"),
        (
            "产品进展",
            "技术突破|工程突破|产线流片|成功研制|实现国产化|实现量产|量产交付|下线仪式",
        ),
        (
            "经营数据",
            "日均.{0,10}(?:token|处理量)|开通量|业务量|月活用户|业务收入|新签合同额|业务总量",
        ),
        (
            "市场综述",
            "复盘|盘后公告|公告速递|股市早|早间快讯|收盘综述|新闻早班车|财经要闻|每日必读|公告精选",
        ),
        ("上市交易", "集中竞价交易|协议转让|协议过户|完成过户|上市流通"),
        (
            "交易异动",
            "大涨|暴涨|大跌|暴跌|走高|走弱|走低|冲高|逆势涨|逆势跌|跌破|股价创|封板|收盘报|涨势|高位震荡",
        ),
        ("业绩说明会", "业绩会|投资者说明会|业绩沟通会|业绩发布会"),
    ]
]
SUBS = [
    (re.compile(k), v)
    for k, v in [
        (
            r"^(?:最新消息|快讯|公告速递|重要进展|全球首次|研报掘金|v观财报|图解|财联社消息|证券时报消息|首席经济学家)",
            "",
        ),
        (r"^\d{5}(?:\.hk)?", ""),
        (r"^(?:中国)?(?:控股)?股份有限关于|^关于|的公告$|公告$", ""),
        (r"^(?:全资|控股)?子(?=获|[\u4e00-\u9fff]{2,12}获药品)", ""),
        (r"(?:获得|获批)(?=药物|药品|临床试验|注册证)", "获"),
        (r"委任|获任|获聘", "聘任"),
        ("董事会秘书", "董秘"),
        (r"(?<=董秘)及", ""),
        ("先生为|女士为", "为"),
        (r"同比(?:减少|下降|下滑|降)", "同比降"),
        (r"同比(?:增长|上升|增)", "同比增"),
        (r"(?<=\d)(万|亿)元", r"\1"),
        (r"(?<=\d)\.0+(?=万|亿|股|%)", ""),
        (r"(?:-|~|—|至)(?=\d+\.?\d*(?:万|亿|%))", "至"),
        ("拟以|计划(?=增持|减持|回购)", "拟"),
        ("公开挂牌转让", "转让"),
        ("正式投产", "投产"),
        ("新纳入", "纳入"),
        ("及注射用", "注射用"),
        (r"至(?:深交所|上交所)(?:创业板|主板|科创板)?上市", "上市"),
    ]
]


@lru_cache(maxsize=32000)
def norm(s):
    for p, v in SUBS:
        s = p.sub(v, s)
    return s


@lru_cache(maxsize=32000)
def details(s):
    return (
        bool(re.search("回应|答复|回复|辟谣|澄清|说明情况", s)),
        bool(re.search("否认|不属实|未能|未获|未通过|并未|尚未|未达|不涉及|未签", s)),
        bool(re.search("撤诉|撤回起诉", s)),
        bool(re.search("更正|修订|补正", s)),
    )


TAPE = {"市场资金", "涨跌停", "龙虎榜", "大宗交易", "交易异动", "行情复述", "成交异动"}


def match(x, y):
    a, b = x["info"], y["info"]
    t = a["type"]
    p, q = a["stem"], b["stem"]
    same = x["day"] == y["day"]
    if details(p) != details(q) and not (
        same
        and t == "债券融资"
        and a["stage"] == b["stage"] == "否认"
        and p.replace("回应投资者", "") == q.replace("回应投资者", "")
    ):
        return ""
    if t != "大宗交易" and any("月" in z["title"] or "-" in z["title"] for z in (x, y)):
        days = [
            [
                (int(m), int(d))
                for m, d in re.findall(r"(\d{1,2})[月-](\d{1,2})(?:日|\))", z["title"])
            ]
            for z in (x, y)
        ]
        if days[0] and days[1] and days[0] != days[1]:
            return ""
    if ("扣非" in p) != ("扣非" in q) and t == "业绩数据":
        return ""
    for k in ("period", "direction", "year", "board"):
        f, g = a["attrs"][k], b["attrs"][k]
        if f and g and f != g:
            return ""
    if t in TAPE or t in (
        "股东会",
        "专利",
        "回购",
        "质押解禁",
        "股权激励",
        "现金分红",
        "债券融资",
        "技术适配",
        "产品上线",
        "政策监管",
        "股份捐赠",
    ):
        if (
            t == "回购"
            and a["stage"] == b["stage"] == "计划"
            and same
            and len(p) >= 10
            and norm(p) == norm(q)
            and a["attrs"]["cumulative"] == b["attrs"]["cumulative"]
        ):
            return "同日同一回购方案与区间"
        if (
            t == "质押解禁"
            and same
            and all("补充质押" in s for s in (p, q))
            and a["attrs"]["actionPledge"] == b["attrs"]["actionPledge"] == "质押"
        ):
            actors = [
                grab(
                    r"([\u4e00-\u9fff]{2,3}?)(?:补充)?质押\d",
                    re.sub("控股股东|实控人|实际控制人", "", s),
                )
                for s in (p, q)
            ]
            if (
                actors[0]
                and actors[0] == actors[1]
                and a["amounts"].get("股数") == b["amounts"].get("股数")
                and "股数" in a["amounts"]
                and a["stage"] == b["stage"]
            ):
                return "同日同一股东补充质押同股数"
        return None
    if not same and (
        t
        in (
            "股东增持",
            "股东减持",
            "管理层变动",
            "互动答复",
            "未分类资讯",
            "经营数据",
            "基金动态",
            "市场综述",
        )
        or abs(x["published"] - y["published"]) > 86400000
    ):
        return None
    if a["stage"] != b["stage"] and not (
        p.startswith("重要进展") or q.startswith("重要进展")
    ):
        return None
    if t in ("业绩数据", "业绩预告") and a["attrs"]["period"] != b["attrs"]["period"]:
        return None
    l, r = sorted((norm(p), norm(q)), key=len)
    if l == r and len(l) >= 6 and (same or len(l) >= 10):
        return "规范同义词、单位及公告格式后相同"
    if t == "管理层变动" and same and "辞任" in l and "辞任" in r:
        names = [
            grab(r"^(?:独立)?董事([\u4e00-\u9fff]{2,4})辞任$", s)
            or grab(r"^([\u4e00-\u9fff]{2,4})辞任(?:独立)?董事$", s)
            for s in (p, q)
        ]
        if names[0] and names[0] == names[1] and ("独立" in p) == ("独立" in q):
            return "同日同名董事辞任"
    if (
        t == "重大项目"
        and same
        and all("启动" in s for s in (l, r))
        and l.replace("启动", "") == r.replace("启动", "")
        and len(l) >= 9
    ):
        return "同名项目启动"
    if (
        t == "诉讼仲裁"
        and same
        and all("涉诉金额" in s for s in (l, r))
        and a["attrs"]["cumulative"] == b["attrs"]["cumulative"]
    ):
        values = [grab(r"涉诉金额(\d+(?:\.\d+)?[亿万])", s) for s in (l, r)]
        if values[0] and values[0] == values[1]:
            return "同日同口径涉诉金额"
    if (
        t == "公司投资"
        and same
        and a["stage"] == "计划"
        and all("增资" in s for s in (p, q))
    ):
        values = [grab(r"(\d+\.\d+[万亿])元", s) for s in (p, q)]
        if (
            values[0]
            and values[0] == values[1]
            and (
                (
                    "子拟增资扩股" in l
                    and "子拟增资扩股" in r
                    and not re.search("子[\u4e00-\u9fff]{2,6}拟增资", l + r)
                )
                or re.search(
                    "[\u4e00-\u9fff]{4}", common(l.split("增资")[0], r.split("增资")[0])
                )
            )
        ):
            return "同日增资主体与金额匹配"
    if (
        t == "业绩数据"
        and same
        and a["attrs"]["period"]
        and a["attrs"]["metric"] == b["attrs"]["metric"]
    ):
        vs = [grab(r"(亏损\d+\.\d+[亿万])", s) for s in (l, r)]
        if vs[0] and vs[0] == vs[1] and ("扣非" in l) == ("扣非" in r):
            return "同报告期同亏损金额"
    if (
        t
        in (
            "未分类资讯",
            "产品进展",
            "临床研发",
            "业务故障",
            "技术适配",
            "上市进程",
            "经营数据",
            "合作进展",
            "研报观点",
            "医保目录",
        )
        and same
        and len(l) >= 14
        and len(r) - len(l) <= 6
    ):
        if (
            re.findall(r"[a-z0-9.%]+", l) == re.findall(r"[a-z0-9.%]+", r)
            and SequenceMatcher(None, l, r, autojunk=False).ratio() >= 0.955
            and (l in r or len(l) != len(r))
        ):
            return "同日长标题近似且数字与型号一致"
    return None


def common(a, b):
    m = SequenceMatcher(None, a, b, autojunk=False).find_longest_match()
    return a[m.a : m.a + m.size]
