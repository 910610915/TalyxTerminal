"""Official Market Screener preset definitions, lookups, and localization helpers."""

from __future__ import annotations

from typing import Any

from talyx_sdk.i18n import mark, t

OFFICIAL_PRESETS: list[dict[str, Any]] = [
    {
        "id": "preset:cn_gainers",
        "name": mark("A-shares gainers"),
        "market": "CN",
        "section": mark("A-shares · lists"),
        "mode": "formula",
        "snapshotOnly": True,
        "scope": {"kind": "market", "market": "CN"},
        "timeframe": "1d",
        "formula": "pct > 0 and not halted",
        "sortBy": "pct",
        "sortDir": "desc",
    },
    {
        "id": "preset:cn_top_turnover",
        "name": mark("Top turnover"),
        "market": "CN",
        "section": mark("A-shares · lists"),
        "mode": "formula",
        "snapshotOnly": True,
        "scope": {"kind": "market", "market": "CN"},
        "timeframe": "1d",
        "formula": "turnover > 0 and not halted",
        "sortBy": "turnover",
        "sortDir": "desc",
    },
    {
        "id": "preset:cn_losers",
        "name": mark("A-shares losers"),
        "market": "CN",
        "section": mark("A-shares · lists"),
        "mode": "formula",
        "snapshotOnly": True,
        "scope": {"kind": "market", "market": "CN"},
        "timeframe": "1d",
        "formula": "pct < 0 and not halted",
        "sortBy": "pct",
        "sortDir": "asc",
    },
    {
        "id": "preset:cn_limit_up",
        "name": mark("Limit-up pool today"),
        "market": "CN",
        "section": mark("A-shares · lists"),
        "mode": "conditions",
        "snapshotOnly": True,
        "scope": {"kind": "market", "market": "CN", "pool": "limit_up"},
        "timeframe": "1d",
        "conditions": [
            {"field": "is_limit_up", "op": "==", "rhs": True, "label": mark("Last equals limit-up price")},
        ],
        "formula": "is_limit_up == True",
        "groupBy": "boards",
        "sortBy": "boards",
        "sortDir": "desc",
    },
    {
        "id": "preset:cn_broken_limit",
        "name": mark("Broken limit-ups"),
        "market": "CN",
        "section": mark("A-shares · lists"),
        "mode": "conditions",
        "snapshotOnly": True,
        "scope": {"kind": "market", "market": "CN", "pool": "broken"},
        "timeframe": "1d",
        "conditions": [
            {"field": "is_broken_limit", "op": "==", "rhs": True, "label": mark("Touched limit-up and broke")},
        ],
        "formula": "is_broken_limit == True",
        "sortBy": "pct",
        "sortDir": "desc",
    },
    {
        "id": "preset:cn_limit_down",
        "name": mark("Limit-down pool today"),
        "market": "CN",
        "section": mark("A-shares · lists"),
        "mode": "conditions",
        "snapshotOnly": True,
        "scope": {"kind": "market", "market": "CN", "pool": "limit_down"},
        "timeframe": "1d",
        "conditions": [
            {"field": "is_limit_down", "op": "==", "rhs": True, "label": mark("Last equals limit-down price")},
        ],
        "formula": "is_limit_down == True",
        "sortBy": "pct",
        "sortDir": "asc",
    },
    {
        "id": "preset:cn_yesterday_limit_up",
        "name": mark("Yesterday's limit-ups"),
        "market": "CN",
        "section": mark("A-shares · lists"),
        "mode": "conditions",
        "snapshotOnly": True,
        "scope": {"kind": "market", "market": "CN", "pool": "yesterday_limit_up"},
        "timeframe": "1d",
        "conditions": [
            {"field": "was_limit_up", "op": "==", "rhs": True, "label": mark("Yesterday's close equalled limit-up")},
        ],
        "formula": "was_limit_up == True",
        "groupBy": "yboards",
        "sortBy": "yboards",
        "sortDir": "desc",
    },
    {
        "id": "preset:cn_margin_net_buy",
        "name": mark("Net financing bought"),
        "market": "CN",
        "section": mark("A-shares · lists"),
        "mode": "conditions",
        "snapshotOnly": True,
        "scope": {"kind": "market", "market": "CN", "pool": "margin"},
        "timeframe": "1d",
        "conditions": [
            {"field": "financing_net_buy", "op": ">", "rhs": 0, "label": mark("Net financing purchase above 0")},
        ],
        "formula": "financing_net_buy > 0",
        "sortBy": "financing_net_buy",
        "sortDir": "desc",
    },
    {
        "id": "preset:cn_breakout_volume",
        "name": mark("Breakout on volume"),
        "market": "CN",
        "section": mark("A-shares · screens"),
        "mode": "conditions",
        "snapshotOnly": False,
        "scope": {"kind": "market", "market": "CN"},
        "timeframe": "1d",
        "conditions": [
            {"field": "close", "op": ">", "rhs": "sma(close, 200)", "label": mark("Close above SMA 200")},
            {"field": "volume", "op": ">", "rhs": "2.5 * sma(volume, 20)", "label": mark("Volume over 2.5x 20D avg")},
            {"field": "rsi(close, 14)", "op": "between", "lo": 50, "hi": 70, "label": mark("RSI 14 between 50 and 70")},
            {"field": "rank(change(close, 20))", "op": ">=", "rhs": 0.90, "label": mark("20D return in top 10%")},
            {"field": "not (st or halted)", "op": "expr", "label": mark("Not ST or halted")},
        ],
        "formula": "close > sma(close, 200) and volume > 2.5 * sma(volume, 20) and rsi(close, 14).between(50, 70) and rank(change(close, 20)) >= 0.90 and not (st or halted)",
        "sortBy": "pct",
        "sortDir": "desc",
    },
    {
        "id": "preset:cn_new_60d_highs",
        "name": mark("New 60-day highs"),
        "market": "CN",
        "section": mark("A-shares · screens"),
        "mode": "formula",
        "snapshotOnly": False,
        "scope": {"kind": "market", "market": "CN"},
        "timeframe": "1d",
        "formula": "close >= highest(high, 60) and not halted",
        "sortBy": "pct",
        "sortDir": "desc",
    },
    {
        "id": "preset:us_gainers",
        "name": mark("US gainers"),
        "market": "US",
        "section": mark("US"),
        "mode": "formula",
        "snapshotOnly": True,
        "scope": {"kind": "market", "market": "US"},
        "timeframe": "1d",
        "formula": "pct > 0 and close >= 1 and turnover >= 1000000 and assetClass != 'warrant'",
        "sortBy": "pct",
        "sortDir": "desc",
    },
    {
        "id": "preset:us_losers",
        "name": mark("US losers"),
        "market": "US",
        "section": mark("US"),
        "mode": "formula",
        "snapshotOnly": True,
        "scope": {"kind": "market", "market": "US"},
        "timeframe": "1d",
        "formula": "pct < 0 and close >= 1 and turnover >= 1000000 and assetClass != 'warrant'",
        "sortBy": "pct",
        "sortDir": "asc",
    },
    {
        "id": "preset:us_active",
        "name": mark("US most active"),
        "market": "US",
        "section": mark("US"),
        "mode": "formula",
        "snapshotOnly": True,
        "scope": {"kind": "market", "market": "US"},
        "timeframe": "1d",
        "formula": "turnover > 0",
        "sortBy": "turnover",
        "sortDir": "desc",
    },
    {
        "id": "preset:hk_turnover",
        "name": mark("HK turnover leaders"),
        "market": "HK",
        "section": mark("HK"),
        "mode": "formula",
        "snapshotOnly": True,
        "scope": {"kind": "market", "market": "HK"},
        "timeframe": "1d",
        "formula": "turnover > 0",
        "sortBy": "turnover",
        "sortDir": "desc",
    },
    {
        "id": "preset:hk_gainers",
        "name": mark("HK gainers"),
        "market": "HK",
        "section": mark("HK"),
        "mode": "formula",
        "snapshotOnly": True,
        "scope": {"kind": "market", "market": "HK"},
        "timeframe": "1d",
        "formula": "pct > 0 and close >= 0.5 and turnover >= 1000000 and assetClass != 'warrant'",
        "sortBy": "pct",
        "sortDir": "desc",
    },
    {
        "id": "preset:hk_losers",
        "name": mark("HK losers"),
        "market": "HK",
        "section": mark("HK"),
        "mode": "formula",
        "snapshotOnly": True,
        "scope": {"kind": "market", "market": "HK"},
        "timeframe": "1d",
        "formula": "pct < 0 and close >= 0.5 and turnover >= 1000000 and assetClass != 'warrant'",
        "sortBy": "pct",
        "sortDir": "asc",
    },
    {
        "id": "preset:tw_turnover",
        "name": mark("TW turnover leaders"),
        "market": "TW",
        "section": mark("Taiwan"),
        "mode": "formula",
        "snapshotOnly": True,
        "scope": {"kind": "market", "market": "TW"},
        "timeframe": "1d",
        "formula": "turnover > 0",
        "sortBy": "turnover",
        "sortDir": "desc",
    },
    {
        "id": "preset:tw_gainers",
        "name": mark("TW gainers"),
        "market": "TW",
        "section": mark("Taiwan"),
        "mode": "formula",
        "snapshotOnly": True,
        "scope": {"kind": "market", "market": "TW"},
        "timeframe": "1d",
        "formula": "pct > 0 and close >= 5 and turnover >= 5000000 and assetClass != 'warrant'",
        "sortBy": "pct",
        "sortDir": "desc",
    },
    {
        "id": "preset:tw_losers",
        "name": mark("TW losers"),
        "market": "TW",
        "section": mark("Taiwan"),
        "mode": "formula",
        "snapshotOnly": True,
        "scope": {"kind": "market", "market": "TW"},
        "timeframe": "1d",
        "formula": "pct < 0 and close >= 5 and turnover >= 5000000 and assetClass != 'warrant'",
        "sortBy": "pct",
        "sortDir": "asc",
    },
    {
        "id": "preset:tw_high_yield",
        "name": mark("TW high dividend yield"),
        "market": "TW",
        "section": mark("Taiwan"),
        "mode": "formula",
        "snapshotOnly": True,
        "scope": {"kind": "market", "market": "TW"},
        "timeframe": "1d",
        "formula": "dy >= 5 and close >= 10 and turnover >= 10000000",
        "sortBy": "dy",
        "sortDir": "desc",
    },
    {
        "id": "preset:crypto_gainers",
        "name": mark("Crypto gainers"),
        "market": "crypto",
        "section": mark("Crypto"),
        "mode": "formula",
        "snapshotOnly": True,
        "scope": {"kind": "market", "market": "crypto"},
        "timeframe": "1d",
        "formula": "pct > 0",
        "sortBy": "pct",
        "sortDir": "desc",
    },
    {
        "id": "preset:crypto_market_cap",
        "name": mark("Crypto top market cap"),
        "market": "crypto",
        "section": mark("Crypto"),
        "mode": "formula",
        "snapshotOnly": True,
        "scope": {"kind": "market", "market": "crypto"},
        "timeframe": "1d",
        "formula": "market_cap > 0",
        "sortBy": "market_cap",
        "sortDir": "desc",
    },
    {
        "id": "preset:crypto_highest_funding",
        "name": mark("Highest funding"),
        "market": "crypto",
        "section": mark("Crypto"),
        "mode": "formula",
        "snapshotOnly": True,
        "scope": {"kind": "market", "market": "crypto", "marketType": "swap"},
        "timeframe": "1d",
        "formula": "funding_8h > -100",
        "sortBy": "funding_8h",
        "sortDir": "desc",
    },
    {
        "id": "preset:crypto_oi",
        "name": mark("Open interest leaders"),
        "market": "crypto",
        "section": mark("Crypto"),
        "mode": "formula",
        "snapshotOnly": True,
        "scope": {"kind": "market", "market": "crypto", "marketType": "swap"},
        "timeframe": "1d",
        "formula": "oi > 0",
        "sortBy": "oi",
        "sortDir": "desc",
    },
    {
        "id": "preset:cn_pullback_script",
        "name": mark("Pullback after a limit-up"),
        "market": "CN",
        "section": mark("A-shares · screens"),
        "mode": "script",
        "snapshotOnly": False,
        "scope": {"kind": "market", "market": "CN"},
        "timeframe": "1d",
        "script": (
            'SCREEN = {"lookback_days": 90, "fields": ["open", "high", "low", "close", "volume"], "adjusted": True}\n\n'
            "def screen(m):\n"
            "    out = []\n"
            "    for s in m.instruments:\n"
            "        c, l, v = s.close, s.low, s.volume\n"
            "        if len(c) < 20:\n"
            "            continue\n"
            "        rets = (c[1:] / c[:-1]) - 1.0\n"
            "        hit = [i + 1 for i in range(max(0, len(rets) - 60), len(rets) - 3) if rets[i] >= 0.095]\n"
            "        if not hit:\n"
            "            continue\n"
            "        a = hit[-1]\n"
            "        if l[a + 1:].min() < c[a]:\n"
            "            continue\n"
            "        if not (v[-2] < v[-3] < v[-4]):\n"
            "            continue\n"
            "        if c[-1] > c[a:-1].max():\n"
            "            out.append(s)\n"
            "    return out\n"
        ),
        "sortBy": "pct",
        "sortDir": "desc",
    },
]

PRESETS: list[dict[str, Any]] = OFFICIAL_PRESETS
PRESETS_BY_ID: dict[str, dict[str, Any]] = {p["id"]: p for p in OFFICIAL_PRESETS}


def localize_presets() -> list[dict[str, Any]]:
    """Return fresh localized copies of ``OFFICIAL_PRESETS`` for display."""
    out: list[dict[str, Any]] = []
    for p in OFFICIAL_PRESETS:
        item = dict(p)
        item["name"] = t(p["name"])
        item["section"] = t(p["section"])
        if p.get("conditions"):
            item["conditions"] = [
                {**c, "label": t(c["label"])} if c.get("label") else dict(c)
                for c in p["conditions"]
            ]
        out.append(item)
    return out
