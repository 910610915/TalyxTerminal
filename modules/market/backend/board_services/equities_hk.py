"""HK equities snapshot fetcher, Tencent fallback, and cross-market industry resolution."""

from __future__ import annotations

from typing import Any

from talyx_sdk.i18n import t

from ..common import MarketError
from ..routing import in_worker
from .common import _opt_float
from .parsers import parse_eastmoney_hk_list

_HK_CORE_FALLBACK: tuple[tuple[str, str, str], ...] = (
    ("00700.HK", "腾讯控股", "互联网"),
    ("09988.HK", "阿里巴巴-W", "互联网"),
    ("03690.HK", "美团-W", "互联网"),
    ("09618.HK", "京东集团-SW", "互联网"),
    ("09999.HK", "网易-S", "互联网"),
    ("09888.HK", "百度集团-SW", "互联网"),
    ("01024.HK", "快手-W", "互联网"),
    ("09961.HK", "携程集团-S", "互联网"),
    ("01810.HK", "小米集团-W", "消费电子"),
    ("00981.HK", "中芯国际", "半导体"),
    ("00992.HK", "联想集团", "硬件设备"),
    ("02382.HK", "舜宇光学科技", "消费电子"),
    ("00285.HK", "比亚迪电子", "消费电子"),
    ("00005.HK", "汇丰控股", "银行"),
    ("00939.HK", "建设银行", "银行"),
    ("01398.HK", "工商银行", "银行"),
    ("03988.HK", "中国银行", "银行"),
    ("03968.HK", "招商银行", "银行"),
    ("01299.HK", "友邦保险", "保险"),
    ("02318.HK", "中国平安", "保险"),
    ("02628.HK", "中国人寿", "保险"),
    ("00388.HK", "香港交易所", "综合金融"),
    ("01211.HK", "比亚迪股份", "汽车"),
    ("00175.HK", "吉利汽车", "汽车"),
    ("02015.HK", "理想汽车-W", "汽车"),
    ("09868.HK", "小鹏汽车-W", "汽车"),
    ("09866.HK", "蔚来-SW", "汽车"),
    ("00883.HK", "中国海洋石油", "能源"),
    ("00857.HK", "中国石油股份", "能源"),
    ("00386.HK", "中国石油化工股份", "能源"),
    ("01088.HK", "中国神华", "能源"),
    ("00941.HK", "中国移动", "电讯"),
    ("00728.HK", "中国电信", "电讯"),
    ("00762.HK", "中国联通", "电讯"),
    ("02020.HK", "安踏体育", "消费"),
    ("09633.HK", "农夫山泉", "消费"),
    ("06690.HK", "海尔智家", "消费"),
    ("01876.HK", "百威亚太", "消费"),
    ("02269.HK", "药明生物", "医药"),
    ("01177.HK", "中国生物制药", "医药"),
    ("01093.HK", "石药集团", "医药"),
    ("00016.HK", "新鸿基地产", "地产"),
    ("01113.HK", "长实集团", "地产"),
    ("00001.HK", "长和", "综合企业"),
    ("00002.HK", "中电控股", "公用事业"),
    ("00669.HK", "创科实业", "工业"),
    ("02899.HK", "紫金矿业", "原材料"),
)


class HkEquitiesService:
    """HK live snapshot fetcher (Eastmoney + Tencent fallback) and industry resolver."""

    def __init__(self, board: Any) -> None:
        self.board = board

    async def _fetch_hk_tencent_fallback(self) -> dict[str, Any] | None:
        """Build HK blue-chip snapshot + treemap from Tencent batch quotes when Eastmoney push2delay is unreachable."""
        b = self.board
        if not b._source_enabled("tencent") or not b._can_refresh(b.tencent_quote_url):
            return None
        meta_by_code = {c: (n, ind) for c, n, ind in _HK_CORE_FALLBACK}
        tc_map = await b._fetch_tencent_batch([("HK", c) for c, _, _ in _HK_CORE_FALLBACK])
        if not tc_map:
            return None
        built = await in_worker(self._build_hk_tencent_snapshot, tc_map, meta_by_code)
        return built if built["rows"] else None

    def _build_hk_tencent_snapshot(
        self, tc_map: dict[str, dict[str, Any]], meta_by_code: dict[str, tuple[str, str]]
    ) -> dict[str, Any]:
        rows: list[dict[str, Any]] = []
        by_ind: dict[str, list[dict[str, Any]]] = {}
        for code, q in tc_map.items():
            last = _opt_float(q.get("last") or q.get("price"))
            if last is None or last <= 0:
                continue
            prev = _opt_float(q.get("prevClose"))
            pct_v = _opt_float(q.get("changePct"))
            if pct_v is None and prev and prev > 0:
                pct_v = round((last / prev - 1.0) * 100.0, 2)
            vol = _opt_float(q.get("volume"))
            to = _opt_float(q.get("turnover"))
            if to is None and vol is not None:
                to = vol * last
            fb_name, fb_ind = meta_by_code.get(code, (code, "Other"))
            row = {
                "instrumentId": self.board.market.identity.find_code("HK", code),
                "code": code, "symbol": code,
                "name": str(q.get("name") or fb_name).strip() or fb_name,
                "market": "HK", "venue": "HK", "ccy": "HKD",
                "dp": 2 if last >= 1.0 else 3, "last": last, "prev": prev,
                "pct": round(pct_v, 2) if pct_v is not None else None,
                "volume": vol, "turnover": to, "industry": fb_ind,
            }
            rows.append(row)
            if (to or 0.0) > 0 and pct_v is not None:
                by_ind.setdefault(fb_ind, []).append(row)
        rows.sort(key=lambda r: -(r.get("turnover") or 0.0))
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
                    {"name": m["name"], "code": m["code"], "instrumentId": m.get("instrumentId"),
                     "cap": m["turnover"], "pct": m["pct"] or 0.0}
                    for m in members[:25]
                ],
            })
        groups.sort(key=lambda g: -g["cap"])
        return {"total": len(rows), "rows": rows, "mapGroups": groups[:20]}

    async def refresh_hk_snapshot_if_stale(
        self, *, ttl_seconds: float = 20.0, wait: bool = False, force: bool = False, timeout: float | None = 10.0
    ) -> bool:
        b = self.board
        can_em = b._source_enabled("eastmoney") and b._can_refresh(b.hk_snapshot_url)
        can_tc = b._source_enabled("tencent") and b._can_refresh(b.tencent_quote_url)
        if not can_em and not can_tc:
            return False

        async def _fetch() -> None:
            em_err: Exception | None = None
            if can_em:
                try:
                    payload = await b.market.egress.json(
                        "eastmoney",
                        b.hk_snapshot_url,
                        params={
                            "pn": "1", "pz": "5000", "po": "1", "np": "1", "fltt": "2", "invt": "2",
                            "fid": "f6", "fs": "m:128+t:3,m:128+t:4,m:128+t:1,m:128+t:2",
                            "fields": "f2,f3,f5,f6,f8,f9,f10,f12,f14,f20,f23,f100",
                        },
                        timeout=20.0,
                    )
                    parsed_hk = await in_worker(self.board._parse_and_link_hk_snapshot, payload)
                    if parsed_hk.get("rows"):
                        b._hk_snapshot = parsed_hk
                        return
                except (MarketError, OSError, TimeoutError, ValueError, RuntimeError) as exc:
                    em_err = exc
            if can_tc:
                fb_hk = await self.board._fetch_hk_tencent_fallback()
                if fb_hk:
                    b._hk_snapshot = fb_hk
                    return
            if em_err is not None:
                raise em_err
            raise MarketError("source_unavailable", t("Empty HK snapshot"))

        return await b._run_refresh("hk_snapshot", ttl_seconds, _fetch, wait=wait, force=force, timeout=timeout)

    def _parse_and_link_hk_snapshot(self, hk_payload: dict[str, Any]) -> dict[str, Any]:
        parsed = parse_eastmoney_hk_list(hk_payload)
        ind_updates: dict[str, str] = {}
        for row in parsed.get("rows") or []:
            ind = str(row.get("industry") or "").strip()
            code = str(row.get("code") or "").strip()
            if not code:
                continue
            iid = self.board.market.identity.find_code("HK", code)
            if iid:
                row["instrumentId"] = iid
                if ind and ind != "Other":
                    ind_updates[iid] = ind
        if ind_updates:
            self.board.market.identity.set_industries(ind_updates)
        return parsed

    def load_hk_snapshot(self, hk_payload: dict[str, Any]) -> None:
        self.board._hk_snapshot = self.board._parse_and_link_hk_snapshot(hk_payload)

    def resolve_industries(self, records: list[dict[str, Any]]) -> dict[str, str]:
        """Resolve real industries from IdentityStore, stored research classification docs, and HK snapshot."""
        if not records:
            return {}
        inst_ids = [r["instrumentId"] for r in records]
        found = self.board.market.identity.industries(inst_ids)
        missing = [r for r in records if not found.get(r["instrumentId"])]
        if not missing:
            return found

        hk_by_code = {
            str(r.get("code") or "").upper(): str(r.get("industry") or "").strip()
            for r in self.board._hk_snapshot.get("rows") or []
            if str(r.get("industry") or "").strip() not in ("", "Other")
        }
        tw_rows = self.board._tw_eod_snapshot.get("rows") or self.board._tw_snapshot.get("rows") or []
        tw_by_code = {
            str(r.get("code") or r.get("symbol") or "").upper(): str(r.get("rawIndustry") or r.get("industry") or "").strip()
            for r in tw_rows
            if str(r.get("rawIndustry") or r.get("industry") or "").strip() not in ("", "Other")
        }
        cls_docs = self.board.market.research.documents["classification"]
        doc_ids_set = set(cls_docs.ids())
        still_missing = self._resolve_direct_industries(missing, found, hk_by_code, tw_by_code, cls_docs, doc_ids_set)
        if still_missing and doc_ids_set:
            self._resolve_market_doc_industries(still_missing, found, cls_docs, doc_ids_set)
        return found

    @staticmethod
    def _resolve_direct_industries(
        missing: list[dict[str, Any]],
        found: dict[str, str],
        hk_by_code: dict[str, str],
        tw_by_code: dict[str, str],
        cls_docs: Any,
        doc_ids_set: set[str],
    ) -> list[dict[str, Any]]:
        still_missing: list[dict[str, Any]] = []
        for rec in missing:
            iid = rec["instrumentId"]
            sym = str(rec.get("symbol") or "").upper()
            if rec.get("venueId") == "HK" and sym in hk_by_code:
                found[iid] = hk_by_code[sym]
                continue
            if rec.get("venueId") == "TW" and sym in tw_by_code:
                found[iid] = tw_by_code[sym]
                continue
            doc = cls_docs.read(iid) if iid in doc_ids_set else None
            if doc and doc.get("rows"):
                rows = doc["rows"]
                chosen = next((x for x in reversed(rows) if x.get("level") == "industry" and x.get("name")), None)
                if chosen is None:
                    chosen = next((x for x in reversed(rows) if x.get("name")), None)
                if chosen and chosen.get("name"):
                    found[iid] = str(chosen["name"]).strip()
                    continue
            still_missing.append(rec)
        return still_missing

    @staticmethod
    def _resolve_market_doc_industries(
        still_missing: list[dict[str, Any]],
        found: dict[str, str],
        cls_docs: Any,
        doc_ids_set: set[str],
    ) -> None:
        markets_needed = {str(r.get("venueId") or "") for r in still_missing if r.get("venueId") in ("CN", "US", "HK", "TW")}
        if not markets_needed:
            return
        by_mkt_code: dict[tuple[str, str], str] = {}
        for mkt in markets_needed:
            mkt_docs = sorted(d for d in doc_ids_set if d.startswith(f"market-{mkt}-"))
            if not mkt_docs:
                continue
            latest = cls_docs.read(mkt_docs[-1])
            for row in (latest or {}).get("rows") or []:
                stock = str(row.get("stock") or "").strip().upper()
                name = str(row.get("name") or "").strip()
                if stock and name:
                    by_mkt_code[(mkt, stock)] = name
        for rec in still_missing:
            mkt = str(rec.get("venueId") or "")
            sym = str(rec.get("symbol") or "").upper()
            ind = by_mkt_code.get((mkt, sym)) or by_mkt_code.get((mkt, sym.split(".", 1)[0]))
            if ind:
                found[rec["instrumentId"]] = ind
