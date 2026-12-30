"""CN A-share board fetchers, sector constituents, limit pools, and industry synthesis."""

from __future__ import annotations

import logging
from typing import Any

from talyx_sdk.i18n import t

from ..common import MarketError, iso_of_ns, now_ns
from ..routing import in_worker
from . import tencent_boards
from .common import _opt_float, shanghai_trade_dates
from .parsers import (
    parse_eastmoney_boards,
    parse_eastmoney_limit_pool,
    parse_eastmoney_stock_clist,
)

logger = logging.getLogger(__name__)

_CN_CSI300_FALLBACK: tuple[tuple[str, str, str], ...] = (
    ("600519.SH", "贵州茅台", "酿酒行业"),
    ("000858.SZ", "五粮液", "酿酒行业"),
    ("000568.SZ", "泸州老窖", "酿酒行业"),
    ("600887.SH", "伊利股份", "食品饮料"),
    ("603288.SH", "海天味业", "食品饮料"),
    ("601398.SH", "工商银行", "银行"),
    ("601939.SH", "建设银行", "银行"),
    ("601288.SH", "农业银行", "银行"),
    ("601988.SH", "中国银行", "银行"),
    ("600036.SH", "招商银行", "银行"),
    ("601166.SH", "兴业银行", "银行"),
    ("000001.SZ", "平安银行", "银行"),
    ("601318.SH", "中国平安", "保险"),
    ("601628.SH", "中国人寿", "保险"),
    ("601601.SH", "中国太保", "保险"),
    ("600030.SH", "中信证券", "证券"),
    ("300059.SZ", "东方财富", "证券"),
    ("601211.SH", "国泰海通", "证券"),
    ("300750.SZ", "宁德时代", "电池"),
    ("002594.SZ", "比亚迪", "汽车整车"),
    ("601012.SH", "隆基绿能", "光伏设备"),
    ("300274.SZ", "阳光电源", "光伏设备"),
    ("600438.SH", "通威股份", "光伏设备"),
    ("688981.SH", "中芯国际", "半导体"),
    ("688041.SH", "海光信息", "半导体"),
    ("688256.SH", "寒武纪", "半导体"),
    ("002371.SZ", "北方华创", "半导体"),
    ("603501.SH", "韦尔股份", "半导体"),
    ("002475.SZ", "立讯精密", "消费电子"),
    ("601138.SH", "工业富联", "消费电子"),
    ("000725.SZ", "京东方A", "光学光电子"),
    ("002415.SZ", "海康威视", "计算机设备"),
    ("600941.SH", "中国移动", "通信服务"),
    ("601728.SH", "中国电信", "通信服务"),
    ("600050.SH", "中国联通", "通信服务"),
    ("000063.SZ", "中兴通讯", "通信设备"),
    ("300308.SZ", "中际旭创", "通信设备"),
    ("300502.SZ", "新易盛", "通信设备"),
    ("600276.SH", "恒瑞医药", "化学制药"),
    ("300760.SZ", "迈瑞医疗", "医疗器械"),
    ("603259.SH", "药明康德", "医疗服务"),
    ("000538.SZ", "云南白药", "中药"),
    ("601857.SH", "中国石油", "石油行业"),
    ("600028.SH", "中国石化", "石油行业"),
    ("600938.SH", "中国海油", "石油行业"),
    ("601088.SH", "中国神华", "煤炭行业"),
    ("601225.SH", "陕西煤业", "煤炭行业"),
    ("601899.SH", "紫金矿业", "有色金属"),
    ("603993.SH", "洛阳钼业", "有色金属"),
    ("601600.SH", "中国铝业", "有色金属"),
    ("600900.SH", "长江电力", "电力行业"),
    ("601985.SH", "中国核电", "电力行业"),
    ("000333.SZ", "美的集团", "家电行业"),
    ("000651.SZ", "格力电器", "家电行业"),
    ("600690.SH", "海尔智家", "家电行业"),
    ("601668.SH", "中国建筑", "工程建设"),
    ("601390.SH", "中国中铁", "工程建设"),
    ("600031.SH", "三一重工", "工程机械"),
    ("601919.SH", "中远海控", "航运港口"),
    ("002352.SZ", "顺丰控股", "物流行业"),
    ("601127.SH", "赛力斯", "汽车整车"),
    ("600104.SH", "上汽集团", "汽车整车"),
    ("000002.SZ", "万科A", "房地产开发"),
    ("600048.SH", "保利发展", "房地产开发"),
    ("601888.SH", "中国中免", "旅游酒店"),
    ("002230.SZ", "科大讯飞", "软件开发"),
    ("600588.SH", "用友网络", "软件开发"),
    ("600019.SH", "宝钢股份", "钢铁行业"),
    ("600309.SH", "万华化学", "化学制品"),
    ("600760.SH", "中航沈飞", "航天航空"),
)


class CnEquitiesService:
    """CN A-shares boards, snapshots, limit pools, sectors, and industry synthesis."""

    def __init__(self, board: Any) -> None:
        self.board = board

    async def refresh_cn_boards_if_stale(
        self, *, ttl_seconds: float = 30.0, wait: bool = False, force: bool = False, timeout: float | None = 8.0
    ) -> bool:
        b = self.board
        can_tc = b._source_enabled("tencent") and b._can_refresh(tencent_boards.BOARD_URL)
        can_em = b._source_enabled("eastmoney") and (b._can_refresh(b.cn_industry_url) or b._can_refresh(b.cn_concept_url))
        if not can_tc and not can_em:
            return False

        async def _fetch() -> None:
            if can_tc:
                try:
                    industries = tencent_boards.board_rows(await tencent_boards.rank_rows(
                        b.market.egress, tencent_boards.BOARD_URL, {"board_type": "hy2"}), "industry")
                    concepts = tencent_boards.board_rows(await tencent_boards.rank_rows(
                        b.market.egress, tencent_boards.BOARD_URL, {"board_type": "gn"}), "concept")
                    if not industries or not concepts:
                        raise MarketError("source_unavailable", t("No data"), source_id="tencent")
                    b._cn_industries, b._cn_concepts = industries, concepts
                    return
                except (MarketError, OSError, ValueError, RuntimeError) as exc:
                    if not can_em:
                        raise
                    logger.debug("Tencent industry/concept rankings unavailable: %s", exc)
            got_any = False
            if b._can_refresh(b.cn_industry_url):
                ind_payload = await b.market.egress.json(
                    "eastmoney",
                    b.cn_industry_url,
                    params={
                        "pn": "1", "pz": "100", "po": "1", "np": "1", "fltt": "2", "invt": "2",
                        "fid": "f3", "fs": "m:90+t:2+f:!50",
                        "fields": "f2,f3,f6,f12,f14,f104,f105,f128,f136,f140,f141",
                    },
                    timeout=15.0,
                )
                inds = parse_eastmoney_boards(ind_payload, kind="industry")
                if inds:
                    b._cn_industries = inds
                    got_any = True
            if b._can_refresh(b.cn_concept_url):
                con_payload = await b.market.egress.json(
                    "eastmoney",
                    b.cn_concept_url,
                    params={
                        "pn": "1", "pz": "150", "po": "1", "np": "1", "fltt": "2", "invt": "2",
                        "fid": "f3", "fs": "m:90+t:3+f:!50",
                        "fields": "f2,f3,f6,f12,f14,f104,f105,f128,f136,f140,f141",
                    },
                    timeout=15.0,
                )
                cons = parse_eastmoney_boards(con_payload, kind="concept", filter_non_theme=True)
                if cons:
                    b._cn_concepts = cons
                    got_any = True
            if not got_any:
                raise MarketError("source_unavailable", t("Empty Eastmoney board list"))

        return await b._run_refresh("cn_boards", ttl_seconds, _fetch, wait=wait, force=force, timeout=timeout)

    async def _fetch_cn_tencent_fallback(self) -> list[dict[str, Any]]:
        """Build CN CSI 300 snapshot from Tencent batch quotes when Eastmoney push2delay is unreachable."""
        b = self.board
        if not b._source_enabled("tencent") or not b._can_refresh(b.tencent_quote_url):
            return []
        meta_by_code = {c: (n, ind) for c, n, ind in _CN_CSI300_FALLBACK}
        tc_map = await b._fetch_tencent_batch([("CN", c) for c, _, _ in _CN_CSI300_FALLBACK])
        if not tc_map:
            return []

        def _build_rows() -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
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
                fb_name, fb_ind = meta_by_code.get(code, (code, ""))
                out.append({
                    "instrumentId": b.market.identity.find_code("CN", code),
                    "code": code, "symbol": code,
                    "name": str(q.get("name") or fb_name).strip() or fb_name,
                    "market": "CN", "venue": "CN", "ccy": "CNY",
                    "dp": 2 if last >= 1.0 else 3, "last": last, "prev": prev,
                    "pct": round(pct_v, 2) if pct_v is not None else None,
                    "volume": vol, "turnover": to, "industry": fb_ind,
                    "sym": False, "crypto": False,
                })
            out.sort(key=lambda r: -(r.get("turnover") or 0.0))
            return out

        return await in_worker(_build_rows)

    async def refresh_cn_csi300_if_stale(
        self, *, ttl_seconds: float = 15.0, wait: bool = False, force: bool = False, timeout: float | None = 8.0
    ) -> bool:
        b = self.board
        can_em = b._source_enabled("eastmoney") and b._can_refresh(b.cn_stock_clist_url)
        can_tc = b._source_enabled("tencent") and b._can_refresh(b.tencent_quote_url)
        if not can_em and not can_tc:
            return False

        async def _fetch() -> None:
            em_err: Exception | None = None
            if can_em:
                try:
                    payload = await b.market.egress.json(
                        "eastmoney",
                        b.cn_stock_clist_url,
                        params={
                            "pn": "1", "pz": "350", "po": "1", "np": "1", "fltt": "2", "invt": "2",
                            "fid": "f6", "fs": "b:BK0500+f:!50",
                            "fields": "f2,f3,f5,f6,f8,f9,f10,f12,f13,f14,f20,f21,f23,f100",
                        },
                        timeout=15.0,
                    )
                    rows = parse_eastmoney_stock_clist(payload, market="CN")
                    if rows:
                        b._cn_csi300_snapshot = rows
                        return
                except (MarketError, OSError, TimeoutError, ValueError, RuntimeError) as exc:
                    em_err = exc
            if can_tc:
                fb_rows = await self.board._fetch_cn_tencent_fallback()
                if fb_rows:
                    b._cn_csi300_snapshot = fb_rows
                    if not b._cn_all_snapshot:
                        b._cn_all_snapshot = fb_rows
                    return
            if em_err is not None:
                raise em_err
            raise MarketError("source_unavailable", t("Empty CN CSI 300 snapshot"))

        return await b._run_refresh("cn_csi300", ttl_seconds, _fetch, wait=wait, force=force, timeout=timeout)

    async def refresh_cn_all_if_stale(
        self, *, ttl_seconds: float = 25.0, wait: bool = False, force: bool = False, timeout: float | None = 12.0
    ) -> bool:
        b = self.board
        can_em = b._source_enabled("eastmoney") and b._can_refresh(b.cn_stock_clist_url)
        can_tc = b._source_enabled("tencent") and b._can_refresh(b.tencent_quote_url)
        if not can_em and not can_tc:
            return False

        async def _fetch() -> None:
            em_err: Exception | None = None
            if can_em:
                try:
                    payload = await b.market.egress.json(
                        "eastmoney",
                        b.cn_stock_clist_url,
                        params={
                            "pn": "1", "pz": "6000", "po": "1", "np": "1", "fltt": "2", "invt": "2",
                            "fid": "f6", "fs": "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048",
                            "fields": "f2,f3,f5,f6,f8,f9,f10,f12,f13,f14,f20,f21,f23,f100",
                        },
                        timeout=20.0,
                    )
                    rows = parse_eastmoney_stock_clist(payload, market="CN")
                    if rows:
                        b._cn_all_snapshot = rows
                        return
                except (MarketError, OSError, TimeoutError, ValueError, RuntimeError) as exc:
                    em_err = exc
            if can_tc:
                fb_rows = await self.board._fetch_cn_tencent_fallback()
                if fb_rows:
                    b._cn_all_snapshot = fb_rows
                    if not b._cn_csi300_snapshot:
                        b._cn_csi300_snapshot = fb_rows
                    return
            if em_err is not None:
                raise em_err
            raise MarketError("source_unavailable", t("Empty CN full-market snapshot"))

        return await b._run_refresh("cn_all", ttl_seconds, _fetch, wait=wait, force=force, timeout=timeout)

    async def refresh_cn_pools_if_stale(
        self, *, ttl_seconds: float = 30.0, wait: bool = False, force: bool = False, timeout: float | None = 8.0
    ) -> bool:
        b = self.board
        if not b._source_enabled("eastmoney") or not any(b._can_refresh(u) for u in b.cn_pool_urls.values()):
            return False

        async def _fetch() -> None:
            latest_day, prev_day = shanghai_trade_dates()
            any_ok = False
            last_err: Exception | None = None
            for pool_name in ("limit_up", "broken", "limit_down", "yesterday_limit_up"):
                url = b.cn_pool_urls.get(pool_name)
                if not url or not b._can_refresh(url):
                    continue
                q_date = prev_day if pool_name == "yesterday_limit_up" else latest_day
                try:
                    payload = await b.market.egress.json(
                        "eastmoney",
                        url,
                        params={
                            "ut": "7eea3edcaed734bea9cbfc24409ed989", "dpt": "wz.ztzt",
                            "Pageindex": "0", "pagesize": "200", "sort": "fbt:asc", "date": q_date,
                        },
                        timeout=15.0,
                    )
                    if not isinstance(payload, dict) or payload.get("data") is None:
                        raise MarketError("source_unavailable", t("Empty Eastmoney pool payload"))
                    await in_worker(self.board.load_cn_pool, pool_name, payload)
                    any_ok = True
                except (MarketError, OSError, TimeoutError, ValueError, RuntimeError) as exc:
                    last_err = exc
                    logger.debug("CN pool %s refresh failed: %s", pool_name, exc)
            if not any_ok:
                raise last_err or MarketError("source_unavailable", t("Empty Eastmoney pool payload"))

        return await b._run_refresh("cn_pools", ttl_seconds, _fetch, wait=wait, force=force, timeout=timeout)

    async def sector_constituents(
        self, code: str, *, board_kind: str = "industry", force: bool = False, timeout: float = 8.0
    ) -> dict[str, Any]:
        """Fetch live constituent stocks and daily change % for a CN industry or concept sector code."""
        b = self.board
        raw = code.strip()
        if not raw:
            return {"code": "", "sectorName": "", "kind": board_kind, "constituents": [], "refreshedAt": iso_of_ns(now_ns())}
        boards = b._cn_concepts if board_kind in ("concept", "concepts") else b._cn_industries
        # An Eastmoney industry ID is unambiguous even when the preferred board
        # catalog uses Tencent's (different) classification.
        if not boards and not (raw.upper().startswith("BK") and raw[2:].isdigit()):
            await self.board.refresh_cn_boards_if_stale(wait=True, timeout=6.0)
            boards = b._cn_concepts if board_kind in ("concept", "concepts") else b._cn_industries
        matched = next(
            (x for x in boards if x["code"].upper() == raw.upper() or x["name"] == raw), None
        )
        clean = matched["code"].upper() if matched else raw.upper()
        sector_name = matched["name"] if matched else raw
        key = f"cn_sector:{clean}"
        if clean.startswith("PT") and clean[2:].isdigit() and b._source_enabled("tencent") and b._can_refresh(tencent_boards.MEMBERS_URL):
            async def _fetch_tencent() -> None:
                items = await tencent_boards.rank_rows(b.market.egress, tencent_boards.MEMBERS_URL, {"board_code": clean.lower()})
                industry = sector_name if board_kind in ("industry", "industries") else ""
                b._cn_sector_constituents[clean] = await in_worker(tencent_boards.member_rows, items, b.market.identity, industry)

            await b._run_refresh(key, 20.0, _fetch_tencent, wait=True, force=force, timeout=timeout)
        elif clean.startswith("BK") and b._source_enabled("eastmoney") and b._can_refresh(b.cn_stock_clist_url):
            async def _fetch() -> None:
                payload = await b.market.egress.json(
                    "eastmoney",
                    b.cn_stock_clist_url,
                    params={
                        "pn": "1", "pz": "200", "po": "1", "np": "1", "fltt": "2", "invt": "2",
                        "fid": "f3", "fs": f"b:{clean}+f:!50",
                        "fields": "f2,f3,f5,f6,f8,f9,f10,f12,f13,f14,f20,f23",
                    },
                    timeout=12.0,
                )
                rows = parse_eastmoney_stock_clist(payload, market="CN")

                def _attach() -> list[dict[str, Any]]:
                    for r in rows:
                        r["instrumentId"] = b.market.identity.find_code("CN", r["code"])
                    return rows

                b._cn_sector_constituents[clean] = await in_worker(_attach)

            await b._run_refresh(key, 20.0, _fetch, wait=True, force=force, timeout=timeout)
        constituents = list(b._cn_sector_constituents.get(clean, []))
        if not constituents and board_kind not in ("concept", "concepts"):
            snap = b._cn_all_snapshot or b._cn_csi300_snapshot
            if snap:
                constituents = [dict(r) for r in snap if str(r.get("industry") or "").strip() == sector_name]
                constituents.sort(key=lambda r: -(r.get("pct") if r.get("pct") is not None else -9999.0))
        return {
            "code": matched["code"] if matched else (clean if clean.startswith("BK") else raw),
            "sectorName": sector_name, "kind": board_kind,
            "constituents": constituents[:200], "refreshedAt": iso_of_ns(now_ns()),
        }

    def load_cn_boards(
        self, industry_payload: dict[str, Any] | None = None, concept_payload: dict[str, Any] | None = None
    ) -> None:
        if industry_payload is not None:
            self.board._cn_industries = parse_eastmoney_boards(industry_payload, kind="industry")
        if concept_payload is not None:
            self.board._cn_concepts = parse_eastmoney_boards(concept_payload, kind="concept", filter_non_theme=True)

    def load_cn_pool(self, pool_name: str, payload: dict[str, Any]) -> list[dict[str, Any]]:
        full_ind = [x["name"] for x in self.board._cn_industries]
        raw_rows = parse_eastmoney_limit_pool(payload, full_industries=full_ind)
        ind_updates: dict[str, str] = {}
        assembled: list[dict[str, Any]] = []
        for row in raw_rows:
            entry = dict(row)
            code = str(entry.get("code") or "").strip()
            ind = str(entry.get("industry") or "").strip()
            if code:
                iid = self.board.market.identity.find_code("CN", code)
                if iid:
                    entry["instrumentId"] = iid
                    if ind:
                        ind_updates[iid] = ind
            assembled.append(entry)
        self.board.market.screener.set_pool_snapshot(pool_name, assembled)
        if ind_updates:
            self.board.market.identity.set_industries(ind_updates)
        return assembled

    def _synthesize_cn_industries(
        self, fallback_items: list[dict[str, Any]] | None = None, *, limit: int = 40
    ) -> list[dict[str, Any]]:
        """Synthesize CN industry board rankings from stock snapshots when Eastmoney ``cn_boards`` is unavailable."""
        source_rows = self.board._cn_all_snapshot or self.board._cn_csi300_snapshot or fallback_items or []
        if not source_rows:
            return []
        skip_names = {"", "-", "Other", "Equities", t("Other"), t("Equities")}
        by_ind: dict[str, list[dict[str, Any]]] = {}
        for r in source_rows:
            ind = str(r.get("industry") or "").strip()
            pct_v = _opt_float(r.get("pct"))
            if ind in skip_names or pct_v is None:
                continue
            by_ind.setdefault(ind, []).append(r)

        out: list[dict[str, Any]] = []
        for ind_name, members in by_ind.items():
            tot_w, weighted_sum, tot_to, up_cnt, dn_cnt = 0.0, 0.0, 0.0, 0, 0
            for m in members:
                pv = float(m["pct"])
                to_v = float(m.get("turnover") or 0.0)
                cap_v = float(m.get("floatCap") or m.get("cap") or 0.0)
                w = to_v if to_v > 0 else (cap_v if cap_v > 0 else 1.0)
                tot_w += w
                weighted_sum += pv * w
                if to_v > 0:
                    tot_to += to_v
                if pv > 0:
                    up_cnt += 1
                elif pv < 0:
                    dn_cnt += 1
            if tot_w <= 0:
                continue
            best = max(members, key=lambda m: (float(m["pct"]), float(m.get("turnover") or 0.0)))
            best_code = str(best.get("code") or best.get("symbol") or "")
            out.append({
                "code": ind_name, "name": ind_name, "kind": "industry",
                "pct": round(weighted_sum / tot_w, 2), "turnover": tot_to,
                "up": up_cnt, "down": dn_cnt, "total": len(members),
                "leader": {"name": str(best.get("name") or best_code), "code": best_code, "pct": round(float(best["pct"]), 2)},
            })
        out.sort(key=lambda x: -(x.get("pct") or -9999.0))
        return out[:limit]

    async def sectors(self, value: dict[str, Any]) -> dict[str, Any]:
        b = self.board
        force = bool(value.get("force", False))
        kind = str(value.get("kind") or "concepts")
        selected_code = str(value.get("code") or "").strip()
        rows_now = b._cn_concepts if kind == "concepts" else b._cn_industries
        await self.board.refresh_cn_boards_if_stale(wait=(not rows_now or force), force=force, timeout=8.0)
        rows = b._cn_concepts if kind == "concepts" else b._cn_industries
        if not rows and kind != "concepts":
            if not b._cn_all_snapshot and not b._cn_csi300_snapshot:
                await self.board.refresh_cn_csi300_if_stale(wait=True, force=force, timeout=6.0)
            rows = await in_worker(self.board._synthesize_cn_industries)
        constituents: list[dict[str, Any]] = []
        if selected_code:
            res_c = await self.board.sector_constituents(selected_code, board_kind=kind, force=force)
            constituents = res_c.get("constituents") or []
        errors = {}
        msg_b = b._localized_error("cn_boards")
        if msg_b:
            errors["cn_boards"] = msg_b
        if selected_code:
            msg_c = b._localized_error(f"cn_sector:{selected_code.upper()}")
            if msg_c:
                errors["constituents"] = msg_c
        return {
            "kind": kind, "sectors": rows, "selectedCode": selected_code or None,
            "constituents": constituents, "marketOpen": b._market_is_open("a-shares"),
            "refreshedAt": iso_of_ns(now_ns()), "errors": errors,
        }

    async def cn_sectors(self, *, kind: str = "industry", limit: int = 50, force: bool = False) -> dict[str, Any]:
        b = self.board
        rows_now = b._cn_concepts if kind in ("concept", "concepts") else b._cn_industries
        await self.board.refresh_cn_boards_if_stale(wait=(not rows_now or force), force=force, timeout=8.0)
        rows = b._cn_concepts if kind in ("concept", "concepts") else b._cn_industries
        if not rows and kind not in ("concept", "concepts"):
            if not b._cn_all_snapshot and not b._cn_csi300_snapshot:
                await self.board.refresh_cn_csi300_if_stale(wait=True, force=force, timeout=6.0)
            rows = await in_worker(self.board._synthesize_cn_industries, limit=limit)
        return {"kind": kind, "boards": rows[:limit], "rows": rows[:limit], "refreshedAt": iso_of_ns(now_ns())}
