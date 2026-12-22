"""Eastmoney and Yahoo payload parsers for Market Board services."""

from __future__ import annotations

from typing import Any

from talyx_sdk.i18n import t

from ..common import NS, iso_of_ns
from .common import _fmt_hhmm, _opt_float, _opt_int, complete_industry_name, is_non_theme_concept


def parse_eastmoney_limit_pool(
    payload: dict[str, Any], *, full_industries: list[str] | set[str] | None = None
) -> list[dict[str, Any]]:
    """Parse Eastmoney ``getTopic{ZT,ZB,DT}Pool`` JSON response."""
    pool = ((payload or {}).get("data") or {}).get("pool") or []
    if not isinstance(pool, list):
        return []
    out: list[dict[str, Any]] = []
    for item in pool:
        if not isinstance(item, dict):
            continue
        code6 = str(item.get("c") or "").strip()
        if not code6:
            continue
        mkt_flag = item.get("m")
        suffix = "SH" if mkt_flag == 1 or code6.startswith("6") else "BJ" if code6.startswith(("8", "4", "92")) else "SZ"
        full_code = f"{code6}.{suffix}"
        raw_p = _opt_float(item.get("p"))
        price = round(raw_p / 1000.0, 4) if raw_p is not None else None
        raw_hybk = str(item.get("hybk") or "").strip()
        industry = complete_industry_name(raw_hybk, full_industries or ())
        zdp_v = _opt_float(item.get("zdp"))
        hs_v = _opt_float(item.get("hs"))
        out.append({
            "code": full_code,
            "symbol": full_code,
            "name": str(item.get("n") or full_code).strip(),
            "market": "CN",
            "ccy": "CNY",
            "dp": 2,
            "price": price,
            "last": price,
            "pct": round(zdp_v, 2) if zdp_v is not None else None,
            "turnover": _opt_float(item.get("amount")),
            "floatCap": _opt_float(item.get("ltsz")),
            "cap": _opt_float(item.get("tshare")),
            "turnPct": round(hs_v, 2) if hs_v is not None else None,
            "boards": _opt_int(item.get("lbc"), 1),
            "firstSeal": _fmt_hhmm(item.get("fbt")),
            "lastSeal": _fmt_hhmm(item.get("lbt")),
            "sealed": _opt_float(item.get("fund")),
            "breaks": _opt_int(item.get("zbc"), 0),
            "industry": industry,
            "rawIndustry": raw_hybk,
        })
    return out


def parse_eastmoney_boards(
    payload: dict[str, Any], *, kind: str = "industry", filter_non_theme: bool = True
) -> list[dict[str, Any]]:
    """Parse Eastmoney ``push2delay`` industry or concept boards list."""
    diff = ((payload or {}).get("data") or {}).get("diff")
    items = list(diff.values()) if isinstance(diff, dict) else diff if isinstance(diff, list) else []
    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        code = str(item.get("f12") or "").strip()
        name = str(item.get("f14") or "").strip()
        if not code or not name:
            continue
        if kind == "concept" and filter_non_theme and is_non_theme_concept(name):
            continue
        pct_v = item.get("f3")
        up_cnt = _opt_int(item.get("f104"), 0) or 0
        dn_cnt = _opt_int(item.get("f105"), 0) or 0
        leader_code = str(item.get("f140") or "").strip()
        leader_mkt = item.get("f141")
        if leader_code:
            l_suf = "SH" if leader_mkt == 1 or leader_code.startswith("6") else "BJ" if leader_code.startswith(("8", "4", "92")) else "SZ"
            leader_code = f"{leader_code}.{l_suf}"
        out.append({
            "code": code,
            "name": name,
            "kind": kind,
            "last": _opt_float(item.get("f2")),
            "pct": _opt_float(pct_v) if _opt_float(pct_v) is not None else 0.0,
            "turnover": _opt_float(item.get("f6")),
            "up": up_cnt,
            "down": dn_cnt,
            "total": up_cnt + dn_cnt,
            "leader": {
                "name": str(item.get("f128") or "").strip(),
                "code": leader_code,
                "pct": _opt_float(item.get("f136")),
            } if item.get("f128") else None,
        })
    return out


def parse_eastmoney_stock_clist(payload: dict[str, Any], *, market: str = "CN") -> list[dict[str, Any]]:
    """Parse Eastmoney ``push2delay`` equity clist (CN CSI300 / sector constituents / full A-share / US stocks)."""
    diff = ((payload or {}).get("data") or {}).get("diff")
    items = list(diff.values()) if isinstance(diff, dict) else diff if isinstance(diff, list) else []
    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_code = str(item.get("f12") or "").strip()
        name = str(item.get("f14") or "").strip()
        if not raw_code or not name:
            continue
        if market == "CN":
            mkt_flag = item.get("f13")
            suffix = "SH" if mkt_flag == 1 or raw_code.startswith("6") else "BJ" if raw_code.startswith(("8", "4", "92")) else "SZ"
            code = f"{raw_code}.{suffix}"
            ccy = "CNY"
        elif market == "HK":
            code = f"{raw_code.zfill(5)}.HK"
            ccy = "HKD"
        else:
            code = raw_code.upper()
            ccy = "USD"
        last = _opt_float(item.get("f2"))
        industry = str(item.get("f100") or "").strip()
        if industry in ("", "-"):
            industry = ""
        out.append({
            "code": code,
            "symbol": code,
            "name": name,
            "market": market,
            "venue": market,
            "ccy": ccy,
            "dp": 2 if (last or 1.0) >= 1.0 else 3,
            "last": last,
            "pct": _opt_float(item.get("f3")),
            "volume": _opt_float(item.get("f5")),
            "turnover": _opt_float(item.get("f6")),
            "turnPct": _opt_float(item.get("f8")),
            "volRatio": _opt_float(item.get("f10")),
            "pe": _opt_float(item.get("f9")),
            "pb": _opt_float(item.get("f23")),
            "cap": _opt_float(item.get("f20")),
            "floatCap": _opt_float(item.get("f21")),
            "industry": industry,
            "sym": market == "US",
            "crypto": False,
        })
    return out


def parse_eastmoney_hk_list(payload: dict[str, Any]) -> dict[str, Any]:
    """Parse Eastmoney HK full stock list and construct industry × turnover treemap groups."""
    diff = ((payload or {}).get("data") or {}).get("diff")
    items = list(diff.values()) if isinstance(diff, dict) else diff if isinstance(diff, list) else []
    rows: list[dict[str, Any]] = []
    by_ind: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        code = str(item.get("f12") or "").strip().zfill(5)
        name = str(item.get("f14") or "").strip()
        if not code or not name:
            continue
        last = _opt_float(item.get("f2"))
        pct_v = _opt_float(item.get("f3"))
        turnover = _opt_float(item.get("f6"))
        industry = str(item.get("f100") or "").strip() or "Other"
        if industry == "-":
            industry = "Other"
        row = {
            "code": f"{code}.HK",
            "symbol": f"{code}.HK",
            "name": name,
            "market": "HK",
            "venue": "HK",
            "ccy": "HKD",
            "dp": 2 if (last or 0) >= 1 else 3,
            "last": last,
            "pct": pct_v,
            "volume": _opt_float(item.get("f5")),
            "turnover": turnover,
            "turnPct": _opt_float(item.get("f8")),
            "volRatio": _opt_float(item.get("f10")),
            "pe": _opt_float(item.get("f9")),
            "pb": _opt_float(item.get("f23")),
            "cap": _opt_float(item.get("f20")),
            "industry": industry,
        }
        rows.append(row)
        if (turnover or 0.0) > 0 and pct_v is not None:
            by_ind.setdefault(industry, []).append(row)

    groups: list[dict[str, Any]] = []
    for ind_name, members in by_ind.items():
        members.sort(key=lambda r: -(r["turnover"] or 0.0))
        tot_to = sum(r["turnover"] or 0.0 for r in members)
        if tot_to <= 0:
            continue
        w_pct = sum((r["pct"] or 0.0) * (r["turnover"] or 0.0) for r in members) / tot_to
        groups.append({
            "name": t("Other") if ind_name == "Other" else ind_name,
            "cap": tot_to,
            "pct": round(w_pct, 2),
            "stocks": [
                {"name": m["name"], "code": m["code"], "cap": m["turnover"], "pct": m["pct"] or 0.0}
                for m in members[:25]
            ],
        })
    groups.sort(key=lambda g: -g["cap"])
    return {
        "total": int(((payload or {}).get("data") or {}).get("total") or len(rows)),
        "rows": rows,
        "mapGroups": groups[:20],
    }


def parse_eastmoney_margin_history(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Parse Eastmoney ``RPTA_WEB_RZRQ_LSHJ`` market-wide financing/lending balance history."""
    result = payload.get("result") if isinstance(payload, dict) else None
    data = (result or {}).get("data") if isinstance(result, dict) else None
    if not isinstance(data, list):
        return []
    seen: set[str] = set()
    rows: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        d = str(item.get("DIM_DATE") or item.get("DATE") or "")[:10]
        if len(d) != 10 or d in seen:
            continue
        seen.add(d)
        fin_bal = _opt_float(item.get("RZYE"))
        lend_bal = _opt_float(item.get("RQYE"))
        total_bal = _opt_float(item.get("RZRQYE"))
        net_buy = _opt_float(item.get("RZJME"))
        if fin_bal is None and total_bal is None:
            continue
        rows.append({
            "date": d,
            "financingBalance": fin_bal if fin_bal is not None else total_bal,
            "lendingBalance": lend_bal,
            "totalBalance": total_bal if total_bal is not None else fin_bal,
            "financingNetBuy": net_buy,
        })
    rows.sort(key=lambda r: r["date"])
    return rows


def parse_eastmoney_lhb_seats(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Parse Eastmoney ``RPT_BILLBOARD_DAILYDETAILSBUY`` / ``SELL`` top-5 broker seats."""
    result = payload.get("result") if isinstance(payload, dict) else None
    data = (result or {}).get("data") if isinstance(result, dict) else None
    if not isinstance(data, list):
        return []
    valid = [item for item in data if isinstance(item, dict)]
    if not valid:
        return []

    def _is_multi_day(item: dict[str, Any]) -> bool:
        reason = str(item.get("EXPLANATION") or "")
        return "连续三个交易日" in reason or "三个交易日" in reason

    single_day = [item for item in valid if not _is_multi_day(item)]
    pool = single_day if single_day else valid
    primary_reason = str(pool[0].get("EXPLANATION") or "").strip()
    if primary_reason:
        same_reason = [item for item in pool if str(item.get("EXPLANATION") or "").strip() == primary_reason]
        if same_reason:
            pool = same_reason

    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in pool:
        seat = str(item.get("OPERATEDEPT_NAME") or item.get("OPERATEDEPT_NAME_NEW") or "").strip()
        if not seat or seat in seen:
            continue
        seen.add(seat)
        buy = _opt_float(item.get("BUY")) or 0.0
        sell = _opt_float(item.get("SELL")) or 0.0
        net = _opt_float(item.get("NET"))
        if net is None:
            net = buy - sell
        out.append({
            "seat": seat,
            "seatId": str(item.get("OPERATEDEPT_CODE") or ""),
            "buy": buy,
            "sell": sell,
            "net": net,
            "reason": str(item.get("EXPLANATION") or ""),
        })
    return out[:5]


def _spark_entry_from_meta(
    meta: dict[str, Any],
    closes: list[float],
    *,
    timestamps: list[Any] | None = None,
    volumes: list[Any] | None = None,
) -> dict[str, Any] | None:
    last = _opt_float(meta.get("regularMarketPrice"))
    if last is None and closes:
        last = closes[-1]
    if last is None:
        return None
    prev = _opt_float(
        meta.get("regularMarketPreviousClose")
        or meta.get("previousClose")
        or meta.get("chartPreviousClose")
    )
    pct_v = round((last / prev - 1.0) * 100.0, 2) if (prev and prev > 0) else None
    intraday: list[dict[str, Any]] = []
    if timestamps and len(timestamps) == len(closes):
        vols = volumes if (volumes and len(volumes) == len(closes)) else []
        for idx, (ts, c) in enumerate(zip(timestamps, closes, strict=False)):
            if ts is None:
                continue
            try:
                ts_int = int(ts)
            except (TypeError, ValueError):
                continue
            v = _opt_float(vols[idx]) if idx < len(vols) else 0.0
            intraday.append({
                "t": iso_of_ns(ts_int * NS),
                "c": round(float(c), 4),
                "v": float(v or 0.0),
            })
    sp_vals = [round(x, 4) for x in closes[-80:]]
    return {
        "last": last,
        "prev": prev,
        "pct": pct_v,
        "open": _opt_float(meta.get("regularMarketOpen")),
        "high": _opt_float(meta.get("regularMarketDayHigh")),
        "low": _opt_float(meta.get("regularMarketDayLow")),
        "volume": _opt_float(meta.get("regularMarketVolume")),
        "spark": sp_vals,
        "intradaySpark": sp_vals,
        "intraday": intraday,
    }


def parse_yahoo_spark(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Parse Yahoo ``/v8/finance/spark`` JSON response into ``{yahoo_symbol: {last, prev, pct, spark, intraday}}``."""
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(payload, dict):
        return out
    spark_node = payload.get("spark")
    if isinstance(spark_node, dict) and isinstance(spark_node.get("result"), list):
        for entry in spark_node["result"]:
            if not isinstance(entry, dict):
                continue
            sym = str(entry.get("symbol") or "").strip()
            resp = (entry.get("response") or [{}])[0] if isinstance(entry.get("response"), list) and entry.get("response") else {}
            meta = resp.get("meta") if isinstance(resp, dict) else {}
            ind = ((resp.get("indicators") or {}).get("quote") or [{}])[0] if isinstance(resp, dict) else {}
            raw_ts = resp.get("timestamp") if isinstance(resp, dict) else None
            raw_closes = ind.get("close") or []
            raw_vols = ind.get("volume") or []
            closes: list[float] = []
            ts_clean: list[Any] = []
            vol_clean: list[Any] = []
            has_ts = isinstance(raw_ts, list) and len(raw_ts) == len(raw_closes)
            for idx, x in enumerate(raw_closes):
                if x is None or float(x) != float(x):
                    continue
                closes.append(float(x))
                if has_ts:
                    ts_clean.append(raw_ts[idx])
                    vol_clean.append(raw_vols[idx] if idx < len(raw_vols) else 0.0)
            parsed = _spark_entry_from_meta(
                meta or {},
                closes,
                timestamps=ts_clean if has_ts else None,
                volumes=vol_clean if has_ts else None,
            )
            if sym and parsed is not None:
                out[sym] = parsed
        return out

    for sym, entry in payload.items():
        if not isinstance(entry, dict):
            continue
        raw_ts = entry.get("timestamp")
        raw_closes = entry.get("close") or []
        closes = []
        ts_clean = []
        has_ts = isinstance(raw_ts, list) and len(raw_ts) == len(raw_closes)
        for idx, x in enumerate(raw_closes):
            if x is None or float(x) != float(x):
                continue
            closes.append(float(x))
            if has_ts:
                ts_clean.append(raw_ts[idx])
        parsed = _spark_entry_from_meta(entry, closes, timestamps=ts_clean if has_ts else None)
        if parsed is not None:
            out[str(sym)] = parsed
    return out
