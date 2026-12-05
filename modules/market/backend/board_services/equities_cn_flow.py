"""CN capital-flow datasets: 2-year margin history, top financing buys, and Dragon-Tiger List (LHB)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

import numpy as np

from ..common import MarketError, iso_of_ns, now_ns
from ..routing import in_worker
from ..sources.eastmoney import parse_dragon_tiger, parse_margin
from ..store import SeriesKey
from .common import _opt_float
from .constants import _SHANGHAI
from .parsers import parse_eastmoney_lhb_seats, parse_eastmoney_margin_history

logger = logging.getLogger(__name__)


def _dedupe_lhb_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicate Dragon-Tiger rows by ``(code, date)`` and cleanly merge same-day listing reasons."""
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    order: list[tuple[str, str]] = []
    for r in rows:
        code = str(r.get("code") or "").upper()
        d_str = str(r.get("date") or "")[:10]
        if not code or not d_str:
            continue
        key = (code, d_str)
        reason = str(r.get("reason") or "").strip()
        is_multi_day = "连续三个交易日" in reason or "三个交易日" in reason
        if key not in merged:
            entry = dict(r)
            entry["_reasons"] = [reason] if reason else []
            entry["_is_multi"] = is_multi_day
            merged[key] = entry
            order.append(key)
            continue
        cur = merged[key]
        if reason and reason not in cur["_reasons"]:
            cur["_reasons"].append(reason)
        if cur.get("_is_multi") and not is_multi_day:
            for fld in ("close", "pct", "buy", "sell", "net", "deal"):
                if r.get(fld) is not None:
                    cur[fld] = r[fld]
            cur["_is_multi"] = False
        elif cur.get("close") is None and r.get("close") is not None:
            cur["close"] = r["close"]
            if cur.get("pct") is None:
                cur["pct"] = r.get("pct")
        if not cur.get("buys") and r.get("buys"):
            cur["buys"] = r["buys"]
        if not cur.get("sells") and r.get("sells"):
            cur["sells"] = r["sells"]

    out: list[dict[str, Any]] = []
    for key in order:
        entry = merged[key]
        reasons = entry.pop("_reasons", [])
        entry.pop("_is_multi", None)
        entry["reason"] = "；".join(reasons)
        entry["id"] = f"{key[0]}:{key[1]}"
        out.append(entry)
    return out


class CnFlowService:
    """CN margin history, stock financing net buys, and Dragon-Tiger List (LHB) + broker seats."""

    def __init__(self, board: Any) -> None:
        self.board = board

    async def refresh_cn_margin_if_stale(
        self, *, ttl_seconds: float = 1800.0, wait: bool = False, force: bool = False, timeout: float | None = 12.0
    ) -> bool:
        """Fetch 2-year A-share total financing balance + 000001.SH overlay + top stock net financing buys."""
        b = self.board
        if not b._source_enabled("eastmoney") or not b._can_refresh(b.datacenter_url):
            return False

        async def _fetch() -> None:
            hist_payload = await b._dc_json(
                {
                    "reportName": "RPTA_WEB_RZRQ_LSHJ",
                    "columns": "DIM_DATE,RZYE,RQYE,RZRQYE,RZJME",
                    "pageNumber": "1", "pageSize": "500",
                    "sortColumns": "DIM_DATE", "sortTypes": "-1",
                },
                timeout=20.0,
            )
            series = parse_eastmoney_margin_history(hist_payload)
            if series:
                await self._attach_sse_overlay(series)
                b._cn_margin_series = series
            await self._refresh_cn_stock_margin_top()

        return await b._run_refresh("cn_margin", ttl_seconds, _fetch, wait=wait, force=force, timeout=timeout)

    async def _attach_sse_overlay(self, series: list[dict[str, Any]]) -> None:
        sse_map = await self.board._sse_daily_closes_2y()
        if not sse_map:
            return
        sse_dates = sorted(sse_map.keys())
        last_sse: float | None = None
        idx = 0
        for pt in series:
            d = pt["date"]
            while idx < len(sse_dates) and sse_dates[idx] <= d:
                last_sse = sse_map[sse_dates[idx]]
                idx += 1
            if last_sse is not None:
                pt["sseClose"] = last_sse

    async def _refresh_cn_stock_margin_top(self) -> None:
        b = self.board
        try:
            stock_payload = await b._dc_json(
                {
                    "reportName": "RPTA_WEB_RZRQ_GGMX",
                    "columns": "DATE,SECUCODE,SCODE,SECNAME,RZYE,RZJME",
                    "pageNumber": "1", "pageSize": "50",
                    "sortColumns": "DATE,RZJME", "sortTypes": "-1,-1",
                },
                timeout=20.0,
            )
            parsed_stocks = parse_margin(stock_payload)
            raw_data = ((stock_payload.get("result") or {}).get("data") or [])
            names = {str(x.get("SECUCODE") or "").upper(): str(x.get("SECNAME") or "") for x in raw_data if isinstance(x, dict)}
            if parsed_stocks:
                latest_d = max(r["date"] for r in parsed_stocks)
                snap = {
                    r["code"]: {
                        "code": r["code"],
                        "name": names.get(r["code"], r["code"]),
                        "financingBalance": float(r["financingBalance"]) if r.get("financingBalance") is not None else None,
                        "financingNetBuy": float(r["financingNetBuy"]) if r.get("financingNetBuy") is not None else None,
                    }
                    for r in parsed_stocks if r["date"] == latest_d
                }
                b.market.screener.set_margin_snapshot(list(snap.values()))
        except (MarketError, OSError, TimeoutError, ValueError, RuntimeError) as exc:
            logger.debug("CN stock margin top refresh failed: %s", exc)

    async def _sse_daily_closes_2y(self) -> dict[str, float]:
        """Return ``{YYYY-MM-DD: close}`` for ``000001.SH`` over ~2 years from local store or Yahoo."""
        b = self.board

        def _local() -> dict[str, float]:
            iid = b.market.identity.find_code("CN", "000001.SH")
            if not iid:
                return {}
            cols = b.market.store.last_rows(SeriesKey(iid, "ohlcv", "last", "regular", "1d"), None, 520)
            if not cols or not len(cols.get("time", ())):
                return {}
            out: dict[str, float] = {}
            for i in range(len(cols["time"])):
                c = float(cols["close"][i])
                if np.isfinite(c):
                    out[iso_of_ns(int(cols["time"][i]))[:10]] = round(c, 2)
            return out

        local = await in_worker(_local)
        if len(local) >= 200 or not b._source_enabled("yfinance") or not b._can_refresh(b.yahoo_chart_url):
            return local
        try:
            data = await b.market.egress.json(
                "yfinance",
                f"{b.yahoo_chart_url}/000001.SS",
                params={"range": "2y", "interval": "1d"},
                timeout=10.0,
            )
            res = (((data or {}).get("chart") or {}).get("result") or [{}])[0]
            ts_list = res.get("timestamp") or []
            closes = (((res.get("indicators") or {}).get("quote") or [{}])[0]).get("close") or []
            out = dict(local)
            for ts, c in zip(ts_list, closes, strict=False):
                if c is None or c != c:
                    continue
                d = datetime.fromtimestamp(int(ts), tz=UTC).astimezone(_SHANGHAI).strftime("%Y-%m-%d")
                out[d] = round(float(c), 2)
            return out
        except (MarketError, OSError, TimeoutError, ValueError, RuntimeError):
            return local

    def _cn_margin_top(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Build CN Net financing bought top rows from screener margin snapshots & research/margin docs."""
        b = self.board
        by_id = {it["instrumentId"]: it for it in items if it.get("instrumentId")}
        by_code = {str(it.get("code") or "").upper(): it for it in items if it.get("code")}
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()

        for key, mrow in b.market.screener._margin_snapshots.items():
            nb = _opt_float(mrow.get("financingNetBuy"))
            if nb is None:
                continue
            base = by_id.get(key) or by_code.get(key.upper())
            if base is None:
                iid = b.market.identity.find_code("CN", key) if not key.startswith("vi") else key
                rec = b.market.identity.record(iid) if iid else None
                base = b._local_summary(rec) if rec else {
                    "instrumentId": iid, "symbol": key, "code": key, "name": mrow.get("name") or key,
                    "market": "CN", "ccy": "CNY", "dp": 2, "last": None, "pct": None,
                }
            uid = str(base.get("instrumentId") or base.get("code") or key)
            if uid in seen:
                continue
            seen.add(uid)
            rows.append({**base, "financingNetBuy": nb, "financingBalance": _opt_float(mrow.get("financingBalance"))})

        margin_docs = b.market.research.documents["margin"]
        for iid in margin_docs.ids():
            if iid in seen:
                continue
            doc = margin_docs.read(iid)
            if not doc or not doc.get("rows"):
                continue
            latest = max(doc["rows"], key=lambda r: int(r.get("date") or 0))
            nb = _opt_float(latest.get("financingNetBuy"))
            if nb is None:
                continue
            base = by_id.get(iid)
            if base is None:
                rec = b.market.identity.record(iid)
                if not rec:
                    continue
                base = b._local_summary(rec)
            seen.add(iid)
            rows.append({**base, "financingNetBuy": nb, "financingBalance": _opt_float(latest.get("financingBalance"))})

        rows.sort(key=lambda r: -(r.get("financingNetBuy") or 0.0))
        return rows[:12]

    async def refresh_cn_lhb_if_stale(
        self, *, ttl_seconds: float = 900.0, wait: bool = False, force: bool = False, timeout: float | None = 10.0
    ) -> bool:
        """Fetch latest disclosed Dragon Tiger List (LHB) rows from Eastmoney datacenter."""
        b = self.board
        if not b._source_enabled("eastmoney") or not b._can_refresh(b.datacenter_url):
            return False

        async def _fetch() -> None:
            payload = await b._dc_json(
                {
                    "reportName": "RPT_DAILYBILLBOARD_DETAILSNEW",
                    "columns": "ALL", "pageNumber": "1", "pageSize": "100",
                    "sortColumns": "TRADE_DATE,BILLBOARD_NET_AMT", "sortTypes": "-1,-1",
                },
                timeout=15.0,
            )
            parsed = parse_dragon_tiger(payload)
            raw_data = ((payload.get("result") or {}).get("data") or [])
            names = {str(x.get("SECUCODE") or "").upper(): str(x.get("SECURITY_NAME_ABBR") or "") for x in raw_data if isinstance(x, dict)}

            def _link() -> list[dict[str, Any]]:
                rows: list[dict[str, Any]] = []
                for item in parsed:
                    code = item["code"]
                    d_str = iso_of_ns(int(item["date"]))[:10]
                    rows.append({
                        "id": f"{code}:{d_str}:{item.get('tradeId') or item.get('reason')}",
                        "instrumentId": b.market.identity.find_code("CN", code),
                        "code": code, "symbol": code, "name": names.get(code) or code,
                        "date": d_str, "reason": item.get("reason") or "",
                        "close": _opt_float(item.get("close")), "pct": _opt_float(item.get("changePct")),
                        "buy": _opt_float(item.get("buyAmount")) or 0.0,
                        "sell": _opt_float(item.get("sellAmount")) or 0.0,
                        "net": _opt_float(item.get("netAmount")) or 0.0,
                        "deal": _opt_float(item.get("dealAmount")) or 0.0,
                        "buys": [], "sells": [],
                    })
                return _dedupe_lhb_rows(rows)

            out = await in_worker(_link)
            if out:
                b._cn_lhb = out

        return await b._run_refresh("cn_lhb", ttl_seconds, _fetch, wait=wait, force=force, timeout=timeout)

    async def fetch_cn_lhb_seats(self, code: str, trade_date: str, *, force: bool = False) -> dict[str, list[dict[str, Any]]]:
        """Fetch top-5 buy and sell broker seats for one LHB row."""
        b = self.board
        key_pair = (code.upper(), trade_date[:10])
        if not force and key_pair in b._cn_lhb_seats:
            return b._cn_lhb_seats[key_pair]
        if not b._source_enabled("eastmoney") or not b._can_refresh(b.datacenter_url):
            return {"buys": [], "sells": []}
        sec_code = code.split(".", 1)[0]
        filt = f'(SECURITY_CODE="{sec_code}")(TRADE_DATE=\'{trade_date[:10]}\')'
        buy_payload = await b._dc_json(
            {
                "reportName": "RPT_BILLBOARD_DAILYDETAILSBUY", "columns": "ALL",
                "pageNumber": "1", "pageSize": "10", "sortColumns": "BUY", "sortTypes": "-1", "filter": filt,
            },
            timeout=15.0,
        )
        sell_payload = await b._dc_json(
            {
                "reportName": "RPT_BILLBOARD_DAILYDETAILSSELL", "columns": "ALL",
                "pageNumber": "1", "pageSize": "10", "sortColumns": "SELL", "sortTypes": "-1", "filter": filt,
            },
            timeout=15.0,
        )
        seats = {"buys": parse_eastmoney_lhb_seats(buy_payload), "sells": parse_eastmoney_lhb_seats(sell_payload)}
        b._cn_lhb_seats[key_pair] = seats
        return seats

    async def lhb(self, value: dict[str, Any]) -> dict[str, Any]:
        b = self.board
        force = bool(value.get("force", False))
        seat_code = str(value.get("code") or "").strip()
        seat_date = str(value.get("date") or "").strip()
        await self.board.refresh_cn_lhb_if_stale(wait=(not b._cn_lhb or force), force=force, timeout=8.0)
        seats_out: dict[str, list[dict[str, Any]]] | None = None
        if seat_code and seat_date:
            try:
                seats_out = await self.board.fetch_cn_lhb_seats(seat_code, seat_date, force=force)
            except (MarketError, OSError, TimeoutError, ValueError, RuntimeError) as exc:
                b._record_error("cn_lhb_seats", exc)
        return await in_worker(self._build_lhb_payload, seats_out)

    def _build_lhb_payload(self, seats_out: dict[str, list[dict[str, Any]]] | None) -> dict[str, Any]:
        b = self.board
        raw_rows: list[dict[str, Any]] = []
        for r in b._cn_lhb:
            cached_seats = b._cn_lhb_seats.get((str(r.get("code") or "").upper(), str(r.get("date") or "")[:10]))
            if cached_seats:
                raw_rows.append({**r, "buys": cached_seats["buys"], "sells": cached_seats["sells"]})
            else:
                raw_rows.append(dict(r))

        dt_docs = b.market.research.documents["dragon_tiger"]
        for iid in dt_docs.ids():
            doc = dt_docs.read(iid)
            if not doc or not doc.get("rows"):
                continue
            rec = b.market.identity.record(iid) or {}
            for item in doc["rows"][:20]:
                code = str(item.get("code") or rec.get("symbol") or iid)
                d_str = iso_of_ns(int(item["date"]))[:10] if item.get("date") else ""
                reason = str(item.get("reason") or "")
                raw_rows.append({
                    "id": f"{iid}:{item.get('date')}:{reason}", "instrumentId": iid,
                    "code": code, "name": rec.get("name") or code, "date": d_str, "reason": reason,
                    "close": _opt_float(item.get("close")), "pct": _opt_float(item.get("changePct")),
                    "buy": _opt_float(item.get("buyAmount")) or 0.0,
                    "sell": _opt_float(item.get("sellAmount")) or 0.0,
                    "net": _opt_float(item.get("netAmount")) or 0.0,
                    "deal": _opt_float(item.get("dealAmount")) or 0.0,
                    "buys": item.get("buySeats") or [], "sells": item.get("sellSeats") or [],
                })
        rows = _dedupe_lhb_rows(raw_rows)
        if rows:
            latest_date = max((r.get("date") or "") for r in rows)
            if latest_date:
                rows = [r for r in rows if (r.get("date") or "") == latest_date]
        rows.sort(key=lambda r: (r.get("date") or "", r.get("net") or 0.0), reverse=True)
        errors = {}
        for ek in ("cn_lhb", "cn_lhb_seats"):
            msg = b._localized_error(ek)
            if msg:
                errors[ek] = msg
        return {"rows": rows[:150], "seats": seats_out, "refreshedAt": iso_of_ns(now_ns()), "errors": errors}
