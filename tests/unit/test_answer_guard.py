from copy import deepcopy

import pytest

from modules.agent.backend.stock422.answer_guard.review import review


@pytest.fixture
def data():
    return dict(
        name="样本",
        monitor=dict(day="2025-12-10", close=9.5, prev=10, dayPct=-5, at="10:15", strongest5mPct=2),
        intelligence=dict(mainNetWan=-230, flowDate="2025-12-10"),
        quant=dict(last="2025-12-05", priorDate="2025-11-26", priorRank=30, rank=17),
        backtest=dict(end="2025-12-05", wins=0, closed=0),
        finance=dict(profit=42, notice="2025-11-30"),
    )


@pytest.fixture
def returned():
    return {
        "M": {
            "近五个有数日净额万元": [
                ["2025-12-04", 110],
                ["2025-12-05", -21],
                ["2025-12-08", 110],
                ["2025-12-09", 0],
                ["2025-12-10", -230],
            ]
        },
        "W": {
            "峰值窗口": ["10:10", "10:15", 2],
            "起止收价": [10, 10.2],
            "五分钟量股": 30,
            "同窗成交量股": [48, 50, 49],
            "基准交易日": ["2025-12-05", "2025-12-08", "2025-12-09"],
        },
    }


@pytest.fixture
def report():
    return {
        "年初累计": dict(
            periodEnd="2025-09-30", notice="2025-10-30", profit=-9.1, cash=2.3, revenue=50
        ),
        "Q": {"前一季累计": dict(profit=-6.3, cash=2.8, revenue=40)},
        "财报拆解": {"单季归母亿元": -2.8, "单季经营净现金亿元": -0.5, "单季归母同比%": 12.34},
    }


@pytest.mark.parametrize(
    "q,verdict",
    [
        ("当日涨跌幅绝对值大于3%", "成立"),
        ("当日涨跌幅大于3%", "不成立"),
        ("当日涨跌幅绝对值大于5%", "不成立"),
        ("上一次排名比最近一次更靠前", "不成立"),
        ("最强五分钟成交股数超过此前同窗最大成交股数", "不成立"),
        ("第三季度单季归母净利润大于同期经营净现金", "不成立"),
        ("前三季累计归母净利与第三季度单季归母净利异号", "不成立"),
        ("最近五个有数日主力净流入天数少于三天", "成立"),
        ("最近五个有数日主力净额合计与最后一天主力净额同号", "成立"),
        ("收盘价低于昨收，且日主力净额为负", "成立"),
    ],
)
def test_recompute(data, returned, report, q, verdict):
    original = deepcopy((data, returned, report))
    question = "样本，只判断对错，" + q + "。先答成立或不成立。"
    wrong = ("成立" if verdict == "不成立" else "不成立") + "。"
    out = review(question, data, returned, report, wrong)
    assert out["text"].startswith(verdict + "。") and out["edits"]
    assert review(question, data, returned, report, out["text"])["edits"] == []
    assert (data, returned, report) == original


@pytest.mark.parametrize(
    "q",
    [
        "只判断对错，前三季度累计归母净利润大于2亿元。",
        "只核对，最强五分钟成交股数高于此前同窗最大成交股数。",
        "只判断，回测胜率大于0%。",
        "只判断，收盘价大于8%。",
        "只判断，收盘价大于8元。再说说原因。",
        "只判断，股价下跌是因为主力出货。",
        "假设收盘超过10元。只判断，收盘价大于8元。",
        "只判断，昨天主力净额低于5万元。",
        "只判断，收盘价大于8元，或者昨收价低于9元。",
    ],
)
def test_no_guessing(data, q):
    assert not review(q, data, {}, None, "不成立。")["edits"]


@pytest.mark.parametrize(
    "text",
    [
        "单季归母同比为+12.34%。",
        "前三季度累计减半年报，单季归母为 -9.1 − (-6.3) = -2.8 亿元。",
        "你说“当日主力净额为230万元”，这个方向不对。",
        "如果收盘价为20元。",
        "收盘价为9.50元。",
        "1.90+3.05-2.3+4.23=6.88。",
        "主力净额为-0.023亿元。",
        "假设流通股本约2亿股。",
        "五日里不能把“五天净流出”理解为持续流出。",
        "上半年累计为负，不代表单季亏损。",
        "昨日比较。收盘价为12元。",
        "单季归母净利润为-2.80亿元。",
        "单季归母净利润为-2.8万元。",
    ],
)
def test_do_not_change(data, returned, report, text):
    assert not review("看流通股本、现金和利润", data, returned, report, text)["edits"]


def test_quarter_difference(data, returned, report):
    t = "单季归母利润为 -6.30-(-9.10)=+2.80亿元。其他口径不变。"
    z = review("查看单季数据", data, returned, report, t)
    assert "-2.8000" in z["text"] and z["text"].endswith("其他口径不变。")
    assert not review("查看单季数据", data, returned, None, t)["edits"]
    report["财报拆解"]["单季归母亿元"] = 2.8
    assert review("查看单季数据", data, returned, report, t)["status"] == "incomplete"


def test_stale_reports(data, report):
    report["年初累计"]["notice"] = "2026-01-01"
    assert not review("看看利润", data, {}, report, "单季归母净利润为2.8亿元。")["edits"]


def test_conflicting_dates(data, returned):
    question = "只判断，最近五个有数日主力净流入天数少于三天。"
    returned["M"]["近五个有数日净额万元"][-1][0] = "2025-12-09"
    assert not review(question, data, returned, None, "不成立。")["edits"]


@pytest.mark.parametrize(
    "draft,fixed",
    [
        ("**当日主力方向：反向**", "同向"),
        ("**与同窗比较：放量**", "缩量"),
        ("单季归母净利润为2.8亿元。", "-2.8"),
        ("当日涨跌幅为+5%。", "-5"),
        ("当前五天内三天净流入、两天净流出。", "2天净流入"),
        ("从半年累计到三季度累计，现金和利润的增量方向相反。", "同向"),
        ("同窗基准日没有一天达到这个量。", "3 天达到"),
        ("该窗口内单分钟最大量50股。", "五分钟"),
    ],
)
def test_explicit_claims(data, returned, report, draft, fixed):
    result = review("分析", data, returned, report, draft)
    assert fixed in result["text"] and result["edits"]


def test_direction(data):
    q = "有人说今天主力净流入230万元，这个方向没错吧？请按万元给准确净额。"
    assert "净流出" in review(q, data, {}, None, "方向没错。")["text"]
    data["intelligence"]["flowDate"] = "2025-12-09"
    assert not review(q, data, {}, None, "方向没错。")["edits"]


@pytest.mark.parametrize(
    "question,draft,expected,stamp",
    [
        (
            "填2025年半年报，保留四位",
            "累计归母净利润为-9.1000亿元。",
            "累计归母净利润为-6.3000亿元。",
            "2025-06-30",
        ),
        ("看中报累计营收", "累计营收为50亿元。", "累计营收为40亿元。", "2025-06-30"),
        (
            "看前三季度累计",
            "累计归母净利润为-6.30亿元。",
            "累计归母净利润为-9.10亿元。",
            "2025-09-30",
        ),
        ("查2025年第三季度单季营收", "单季营收为50亿元。", "单季营收为10亿元。", "2025-09-30"),
        (
            "资金表倒数第二个有数日",
            "当日主力净额为-230万元。",
            "当日主力净额为0万元。",
            "2025-12-09",
        ),
        (
            "查12月5日主力资金表",
            "当日主力净额为+230.00万元。",
            "当日主力净额为-21.00万元。",
            "2025-12-05",
        ),
        ("查2025-12-10收盘价", "收盘价为10.00元。", "收盘价为9.50元。", "2025-12-10"),
        ("取前一交易日收盘价", "收盘价为9.50元。", "收盘价为10.00元。", "2025-12-09"),
    ],
)
def test_bound_period(data, returned, report, question, draft, expected, stamp):
    data["monitor"]["prevDay"] = "2025-12-09"
    a = review(question, data, returned, report, draft)
    assert a["text"] == expected and a["verified"] and a["binding"]["period"] == stamp
    assert not review(question, data, returned, report, expected)["edits"]


@pytest.mark.parametrize(
    "question,draft",
    [
        ("填2024年中报", "累计归母净利润为99亿元。"),
        ("查2025年一季报", "累计营收为9亿元。"),
        ("前四季度滚动营收", "累计营收为33亿元。"),
        ("查全年归母", "累计归母净利润为5亿元。"),
        ("看半年报和三季报", "累计归母净利润为-6.30亿元。"),
        ("我要二季度单季", "单季归母净利润为2.20亿元。"),
        ("看第三季度单季", "累计归母净利润为2.20亿元。"),
        ("查去年同期主力", "当日主力净额为12万元。"),
        ("净利润同比", "累计归母净利润为10亿元。"),
        ("查上月末收盘价", "收盘价为2.25元。"),
        ("请填12月9日，用昨收", "收盘价为10.00元。"),
        ("12月8日和9日的收盘价", "收盘价为10.00元。"),
        ("用2025-12-11数据", "收盘价为10.00元。"),
        ("假设昨天涨了", "当日涨跌幅为2%。"),
        ("请按原话引用", "当日主力净额为230万元。"),
        ("算近五日主力净额合计", "当日主力净额为50万元。"),
        ("按倒数第二个交易日", "当日主力净额为230万元。"),
        ("查主力", "当日主力净额为23亿元。"),
        ("查营业收入", "累计归母净利润为99亿元。"),
        ("看累计净利润", "单季归母净利润为-2.80亿元。"),
        ("前两个交易日的收盘价", "收盘价为8元。"),
        ("上上周五收盘价", "收盘价为8元。"),
        ("查询12月8日的主力", "**当日主力方向：反向**"),
    ],
)
def test_ambiguous_or_unavailable(data, returned, report, question, draft):
    a = review(question, data, returned, report, draft)
    assert a["text"] == draft and not a["edits"] and a["status"] == "needs_review" and a["reason"]


@pytest.mark.parametrize("bad", ["missing", "duplicate", "order", "stale", "conflict"])
def test_no_substitution_for_bad_series(data, returned, bad):
    rows = returned["M"]["近五个有数日净额万元"]
    if bad == "missing":
        rows.pop(0)
    elif bad == "duplicate":
        rows[1] = rows[0]
    elif bad == "order":
        rows[0], rows[1] = rows[1], rows[0]
    elif bad == "conflict":
        rows[-1][1] = 100
    else:
        rows[-1][0] = "2025-12-11"
    assert not review("取倒数第二个有数日", data, returned, None, "当日主力净额为+9万元。")["edits"]


def test_rollback(data, returned, report, monkeypatch):
    from modules.agent.backend.stock422.answer_guard import review as api

    original = api._propose

    def corrupt(*args):
        a = original(*args)
        if a["edits"]:
            a["text"] = "累计归母净利润为-9.10亿元。"
        return a

    monkeypatch.setattr(api, "_propose", corrupt)
    text = "累计归母净利润为2.00亿元。"
    out = review("查半年报", data, returned, report, text)
    assert out["text"] == text and out["status"] == "needs_review" and not out["edits"]
