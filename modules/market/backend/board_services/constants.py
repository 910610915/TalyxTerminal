"""Shared constants, URLs, and localized label definitions for Market Board services."""

from __future__ import annotations

import re
from typing import Any
from zoneinfo import ZoneInfo

from talyx_sdk.i18n import mark

from ..sources.eastmoney import DATACENTER_URL as EM_DATACENTER_URL

_SHANGHAI = ZoneInfo("Asia/Shanghai")

EASTMONEY_CLIST_URL = "https://push2delay.eastmoney.com/api/qt/clist/get"
EASTMONEY_POOL_URLS: dict[str, str] = {
    "limit_up": "https://push2ex.eastmoney.com/getTopicZTPool",
    "broken": "https://push2ex.eastmoney.com/getTopicZBPool",
    "limit_down": "https://push2ex.eastmoney.com/getTopicDTPool",
    "yesterday_limit_up": "https://push2ex.eastmoney.com/getTopicZTPool",
}
EASTMONEY_FIN_SUMMARY_URL = EM_DATACENTER_URL
YAHOO_SPARK_URL = "https://query1.finance.yahoo.com/v8/finance/spark"
YAHOO_CHART_URL = "https://query2.finance.yahoo.com/v8/finance/chart"
TENCENT_QUOTE_URL = "https://qt.gtimg.cn/q="
TENCENT_MINUTE_URL = "https://web.ifzq.gtimg.cn/appstock/app/minute/query"

NON_THEME_CONCEPTS: frozenset[str] = frozenset({
    "昨日涨停", "昨日连板", "昨日触板", "昨日涨停_含一字", "昨日连板_含一字",
    "融资融券", "深股通", "沪股通", "陆股通", "北向重仓",
    "标准普尔", "富时罗素", "MSCI中国", "标普概念", "机构重仓", "基金重仓", "社保重仓", "QFII重仓",
    "证金持股", "参股新三板", "转债标的", "可转债", "百元股", "破净股", "低价股", "高价股",
    "上证50", "上证180", "上证380", "沪深300", "中证500", "中证1000", "深成500", "深证100R", "创业板综",
    "HS300_", "上证180_", "上证50_", "中证500_", "预盈预增", "预亏预减", "ST股", "次新股", "注册制次新股",
    "AB股", "AH股", "B股", "微盘股", "超跌", "股权激励", "定增破发", "增持回购",
})

_NON_THEME_PATTERNS = re.compile(
    r"^(?:昨日|HS300|上证\d|中证\d|深证\d|创业板综|MSCI|富时|标普|融资融券|沪股通|深股通|证金|社保|机构重仓|基金重仓|QFII|破净|百元|低价|高价|微盘|ST股|次新)"
)

# Canonical localized display names for well-known global/benchmark symbols
# (ensures English UI never leaks Chinese Baostock names like "上证综合指数" in Global Detail).
KNOWN_BENCHMARK_NAMES: dict[str, str] = {
    "000001.SH": mark("SSE Composite"),
    "399001.SZ": mark("SZSE Component"),
    "399006.SZ": mark("ChiNext"),
    "000300.SH": mark("CSI 300"),
    "000852.SH": mark("CSI 1000"),
    "000905.SH": mark("CSI 500"),
    "000016.SH": mark("SSE 50"),
    "899050.BJ": mark("BSE 50"),
    "^GSPC": mark("S&P 500"),
    "^NDX": mark("Nasdaq 100"),
    "^IXIC": mark("Nasdaq"),
    "^DJI": mark("Dow Jones"),
    "^RUT": mark("Russell 2000"),
    "^VIX": mark("CBOE VIX"),
    "^HSI": mark("HSI"),
    "^HSTECH": mark("HSTECH"),
    "^HSCE": mark("HSCEI"),
    "^TWII": mark("TAIEX"),
    "^TPEX": mark("TPEx Index"),
    "0050.TW": mark("Yuanta Taiwan 50"),
    "^N225": mark("Nikkei 225"),
    "^GDAXI": mark("DAX"),
    "^FTSE": mark("FTSE 100"),
    "^STOXX50E": mark("Euro Stoxx 50"),
    "2YY=F": mark("US 2Y Treasury"),
    "^FVX": mark("US 5Y Treasury"),
    "^TNX": mark("US 10Y Treasury"),
    "^TYX": mark("US 30Y Treasury"),
    "^IRX": mark("US 3M T-Bill"),
    "DX-Y.NYB": mark("US Dollar Index"),
    "CL=F": mark("WTI Crude Oil"),
    "FX:XAUUSD": mark("Gold Spot"),
    "FX:XAGUSD": mark("Silver Spot"),
    "XAUUSD": mark("Gold Spot"),
    "XAGUSD": mark("Silver Spot"),
}

DEFAULT_BENCHMARKS: dict[str, list[dict[str, Any]]] = {
    "a-shares": [
        {"symbol": "000001.SH", "name": mark("SSE"), "code": "000001.SH", "market": "CN", "dp": 2},
        {"symbol": "399001.SZ", "name": mark("SZSE"), "code": "399001.SZ", "market": "CN", "dp": 2},
        {"symbol": "399006.SZ", "name": mark("ChiNext"), "code": "399006.SZ", "market": "CN", "dp": 2},
        {"symbol": "000300.SH", "name": mark("CSI 300"), "code": "000300.SH", "market": "CN", "dp": 2},
        {"symbol": "000852.SH", "name": mark("CSI 1000"), "code": "000852.SH", "market": "CN", "dp": 2},
        {"symbol": "899050.BJ", "name": mark("BSE 50"), "code": "899050.BJ", "market": "CN", "dp": 2},
    ],
    "us": [
        {"symbol": "^GSPC", "name": mark("S&P 500"), "code": "^GSPC", "market": "US", "dp": 2},
        {"symbol": "^IXIC", "name": mark("Nasdaq"), "code": "^IXIC", "market": "US", "dp": 2},
        {"symbol": "^DJI", "name": mark("Dow"), "code": "^DJI", "market": "US", "dp": 2},
        {"symbol": "^RUT", "name": mark("Russell"), "code": "^RUT", "market": "US", "dp": 2},
    ],
    "hk": [
        {"symbol": "^HSI", "name": mark("HSI"), "code": "^HSI", "market": "HK", "dp": 2},
        {"symbol": "^HSTECH", "name": mark("HSTECH"), "code": "^HSTECH", "market": "HK", "dp": 2},
        {"symbol": "^HSCE", "name": mark("HSCEI"), "code": "^HSCE", "market": "HK", "dp": 2},
    ],
    "tw": [
        {"symbol": "^TWII", "name": mark("TAIEX"), "code": "^TWII", "market": "TW", "kind": "index", "dp": 2},
        {"symbol": "^TPEX", "name": mark("TPEx"), "code": "^TPEX", "market": "TW", "kind": "index", "dp": 2},
        {"symbol": "0050.TW", "name": mark("Yuanta Taiwan 50"), "code": "0050.TW", "market": "TW", "kind": "equity", "dp": 2},
    ],
    "crypto": [
        {"symbol": "binance:BTC/USDT", "name": "BTC", "code": "binance:BTC/USDT", "market": "CR", "dp": 2},
        {"symbol": "binance:ETH/USDT", "name": "ETH", "code": "binance:ETH/USDT", "market": "CR", "dp": 2},
        {"symbol": "binance:SOL/USDT", "name": "SOL", "code": "binance:SOL/USDT", "market": "CR", "dp": 2},
        {"symbol": "binance:BNB/USDT", "name": "BNB", "code": "binance:BNB/USDT", "market": "CR", "dp": 2},
    ],
}

# Plan A standard cross-asset macro board:
# Table 0: APAC / Americas / Europe equity indices + Volatility (VIX)
# Table 1: US Treasury 2Y/10Y/30Y + DXY & Major FX + WTI Oil / Spot Gold & Silver + BTC/ETH
DEFAULT_GLOBAL_GROUPS: list[dict[str, Any]] = [
    {
        "name": mark("Asia-Pacific"),
        "table": 0,
        "items": [
            {"symbol": "000001.SH", "name": mark("Shanghai Composite"), "market": "CN", "kind": "index", "dp": 2},
            {"symbol": "^HSI", "name": mark("Hang Seng"), "market": "HK", "kind": "index", "dp": 2},
            {"symbol": "^TWII", "name": mark("TAIEX"), "market": "TW", "kind": "index", "dp": 2},
            {"symbol": "^N225", "name": mark("Nikkei 225"), "market": "US", "kind": "index", "dp": 2},
        ],
    },
    {
        "name": mark("Americas"),
        "table": 0,
        "items": [
            {"symbol": "^GSPC", "name": mark("S&P 500"), "market": "US", "kind": "index", "dp": 2},
            {"symbol": "^NDX", "name": mark("Nasdaq 100"), "market": "US", "kind": "index", "dp": 2},
            {"symbol": "^DJI", "name": mark("Dow Jones"), "market": "US", "kind": "index", "dp": 2},
            {"symbol": "^RUT", "name": mark("Russell 2000"), "market": "US", "kind": "index", "dp": 2},
        ],
    },
    {
        "name": mark("Europe"),
        "table": 0,
        "items": [
            {"symbol": "^GDAXI", "name": mark("DAX"), "market": "US", "kind": "index", "dp": 2},
            {"symbol": "^FTSE", "name": mark("FTSE 100"), "market": "US", "kind": "index", "dp": 2},
            {"symbol": "^STOXX50E", "name": mark("Euro Stoxx 50"), "market": "US", "kind": "index", "dp": 2},
        ],
    },
    {
        "name": mark("Volatility"),
        "table": 0,
        "items": [
            {"symbol": "^VIX", "name": mark("CBOE VIX"), "market": "US", "kind": "index", "dp": 2},
        ],
    },
    {
        "name": mark("Rates"),
        "table": 1,
        "items": [
            {"symbol": "^IRX", "name": mark("US 3M T-Bill"), "market": "US", "kind": "index", "dp": 3, "unit": "%", "isYield": True},
            {"symbol": "^FVX", "name": mark("US 5Y Treasury"), "market": "US", "kind": "index", "dp": 3, "unit": "%", "isYield": True},
            {"symbol": "^TNX", "name": mark("US 10Y Treasury"), "market": "US", "kind": "index", "dp": 3, "unit": "%", "isYield": True},
            {"symbol": "^TYX", "name": mark("US 30Y Treasury"), "market": "US", "kind": "index", "dp": 3, "unit": "%", "isYield": True},
        ],
    },
    {
        "name": mark("FX"),
        "table": 1,
        "items": [
            {"symbol": "DX-Y.NYB", "name": mark("US Dollar Index"), "market": "FX", "kind": "index", "dp": 2},
            {"symbol": "EURUSD=X", "name": "EUR/USD", "market": "FX", "kind": "fx", "dp": 4},
            {"symbol": "USDJPY=X", "name": "USD/JPY", "market": "FX", "kind": "fx", "dp": 2},
            {"symbol": "GBPUSD=X", "name": "GBP/USD", "market": "FX", "kind": "fx", "dp": 4},
            {"symbol": "USDCNY=X", "name": "USD/CNY", "market": "FX", "kind": "fx", "dp": 4},
        ],
    },
    {
        "name": mark("Commodities & Metals"),
        "table": 1,
        "items": [
            {"symbol": "CL=F", "name": mark("WTI Crude Oil"), "market": "US", "kind": "fx", "dp": 2},
            {"symbol": "FX:XAUUSD", "name": mark("Gold Spot"), "market": "FX", "kind": "fx", "dp": 2},
            {"symbol": "FX:XAGUSD", "name": mark("Silver Spot"), "market": "FX", "kind": "fx", "dp": 3},
        ],
    },
    {
        "name": mark("Crypto"),
        "table": 1,
        "items": [
            {"symbol": "binance:BTC/USDT", "name": mark("Bitcoin"), "market": "CR", "kind": "spot", "dp": 2},
            {"symbol": "binance:ETH/USDT", "name": mark("Ethereum"), "market": "CR", "kind": "spot", "dp": 2},
        ],
    },
]

KNOWN_GLOBAL_GROUP_NAMES: dict[str, str] = {
    "Equity indices": mark("Equity indices"),
    "Asia-Pacific": mark("Asia-Pacific"),
    "Americas": mark("Americas"),
    "Europe": mark("Europe"),
    "Volatility": mark("Volatility"),
    "Rates": mark("Rates"),
    "FX": mark("FX"),
    "Commodities & Metals": mark("Commodities & Metals"),
    "Crypto": mark("Crypto"),
}

_MARKET_CALENDAR = {
    "a-shares": "XSHG",
    "CN": "XSHG",
    "us": "XNYS",
    "US": "XNYS",
    "hk": "XHKG",
    "HK": "XHKG",
    "tw": "XTAI",
    "TW": "XTAI",
    "crypto": "24_7",
    "CR": "24_7",
    "FX": "FX_24_5",
}
