"""Opt-in, read-only financial evidence for the Agent research tool."""

import asyncio
from datetime import datetime
from decimal import Decimal

from .evidence import CN


def _metrics(view):
    rows = {}
    for r in view["standard"] + view["extensions"]:
        period = datetime.fromtimestamp(int(r["periodEnd"]) // 10**9, CN).date().isoformat()
        if (
            period != view["periodEnd"]
            or int(r["knownAt"]) > int(view["asOfNs"])
            or r["metric"] in rows
            or (r["scope"] == "extension") != r["metric"].startswith("cn.")
        ):
            raise ValueError("incompatible observation")
        rows[r["metric"]] = r
    return rows


def additions(view, finance):
    if (
        view["periodEnd"] != finance["periodEnd"]
        or view["reportedDate"] != finance["notice"]
        or not view["standardSource"]
        or not view["summarySource"]
        or view["issues"]
        or any(not check["match"] for check in view["checks"])
    ):
        raise ValueError("unmatched reports")
    rows = _metrics(view)

    def read(name, kind, ratio=False):
        r = rows[name]
        if r["periodKind"] != kind or (r["unit"], r["currency"]) != (
            ("ratio", None) if ratio else ("CNY", "CNY")
        ):
            raise ValueError("unit or period mismatch")
        value = Decimal(r["value"])
        if not value.is_finite():
            raise ValueError("invalid amount")
        return value * 100 if ratio else value / 10**8

    keys = {"profit": "net_income", "revenue": "revenue", "cash": "ocf", "core": "core_income"}
    for field, metric in keys.items():
        if abs(read(f"cn.{metric}_ytd", "YTD") - Decimal(str(finance[field]))) > Decimal("1e-8"):
            raise ValueError("summary changed")
    result = {}
    for label, key, kind, ratio in (
        ("单季归母亿元", "net_income_q", "FQ", False),
        ("单季营收亿元", "revenue_q", "FQ", False),
        ("单季扣非亿元", "cn.core_income_q", "FQ", False),
        ("单季经营净现金亿元", "cn.ocf_q", "FQ", False),
        ("单季归母同比%", "net_income_yoy", "FQ", True),
        ("单季营收同比%", "revenue_yoy", "FQ", True),
        ("近四季经营净现金亿元", "ocf_ttm", "TTM", False),
        ("近四季归母亿元", "net_income_ttm", "TTM", False),
    ):
        if key in rows:
            result[label] = float(read(key, kind, ratio))
    if not result:
        raise ValueError("empty view")
    result["口径"] = "单季同比以上年同季绝对值为分母，不表示增速加快。近四季与年初累计分开。"
    result["披露模式"] = view["filingDateMode"]
    return result


async def financial_report(evidence, *, integrated=False, **query):
    """Keep existing Agent fields intact. Failure of enrichment cannot erase the base."""
    await evidence.reports()
    f = evidence.b["finance"]
    packet = {"年初累计": f, **evidence.extra}
    if not integrated:
        return packet
    try:
        view = await asyncio.wait_for(
            evidence.stock("fundamental_view", periodEnd=f["periodEnd"], **query), timeout=5
        )
        packet["财报拆解"] = additions(view, f)
    except Exception:
        packet["提示"] = "整合指标缺失或口径不符，仅提供原始摘要。"
    return packet
