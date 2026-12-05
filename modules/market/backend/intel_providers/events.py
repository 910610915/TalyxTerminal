"""Public event querying, corporate actions, macro filtering, formatting, and pagination."""

from __future__ import annotations

import asyncio
from typing import Any

from talyx_sdk.errors import ContractError
from talyx_sdk.i18n import language as active_language
from talyx_sdk.i18n import t

from ..common import DAY_NS, NS, MarketError, iso_of_ns, now_ns
from ..public_identity import fits, instant, offset
from ..routing import in_worker
from .calendar import is_non_macro_calendar_event
from .common import _clean_stat, _stable_id, provider_display_name


def format_public_event(ev: dict[str, Any], *, ui_language: str | None = None) -> dict[str, Any]:
    kind = ev["kind"]
    mark = "E" if kind == "earnings" else "M" if kind in ("macro", "central_bank") else "F" if kind == "filing" else "N"
    meta = ev.get("meta") or {}
    raw_provider = str(ev["provider"])
    display_provider = "research" if raw_provider == "research" else provider_display_name(raw_provider, ui_language)
    title = str(ev["title"]).strip()
    raw_summary = str(ev.get("summary") or "").strip()
    summary = "" if raw_summary == title else raw_summary

    details: dict[str, Any] = {}
    if kind == "earnings":
        details = {
            "period": ev.get("period"),
            "epsActual": _clean_stat(ev.get("actual")),
            "epsEstimate": _clean_stat(ev.get("forecast")),
            "epsPrevious": _clean_stat(ev.get("previous")),
            "revenue": meta.get("revenue"),
            "revenueYoY": meta.get("revenueYoY"),
            "netIncome": meta.get("netIncome"),
            "netIncomeYoY": meta.get("netIncomeYoY"),
            "periodScope": meta.get("periodScope"),
            "currency": ev.get("currency"),
        }
    elif kind in ("macro", "central_bank"):
        for k, v in (
            ("country", ev.get("country")),
            ("currency", ev.get("currency")),
            ("actual", _clean_stat(ev.get("actual"))),
            ("forecast", _clean_stat(ev.get("forecast"))),
            ("previous", _clean_stat(ev.get("previous"))),
            ("period", ev.get("period")),
            ("reaction", meta.get("reaction")),
        ):
            if v is not None and (k in ("actual", "forecast", "previous", "reaction") or v):
                details[k] = v
    else:
        if meta.get("filingType"):
            details["filingType"] = meta.get("filingType")
        if meta.get("sources"):
            details["sources"] = [provider_display_name(str(s), ui_language) for s in meta["sources"]]

    return {
        "id": ev["id"],
        "kind": kind,
        "mark": mark,
        "provider": display_provider,
        "title": title,
        "summary": summary,
        "time": ev["time"],
        "timeNs": ev["timeNs"],
        "publishedAt": ev["publishedAt"],
        "importance": ev["importance"],
        "instrumentId": ev.get("instrumentId"),
        "symbol": ev.get("symbol"),
        "coin": ev.get("coin"),
        "url": ev.get("url"),
        "details": details,
    }


async def _resolve_event_targets(market: Any, request: dict[str, Any], workspace_id: str | None) -> list[dict[str, Any]]:
    if request.get("instrumentId"):
        rec = await in_worker(market.identity.record, request["instrumentId"])
        if rec is None:
            raise ContractError("not_found", t("Unknown instrument {id}", id=request["instrumentId"]))
        return [rec]
    if request.get("symbol"):
        return [await market.public.record(request["symbol"])]
    if request.get("watchlistId"):
        if not workspace_id:
            raise ContractError("invalid_input", t("watchlistId requires a workspace"))
        wl = market.watchlists.get(workspace_id, request["watchlistId"])
        seen: set[str] = set()
        records: list[dict[str, Any]] = []
        for sec in wl.get("sections") or []:
            for m in sec.get("members") or []:
                inst = m["instrument"]
                if inst["instrumentId"] not in seen:
                    seen.add(inst["instrumentId"])
                    records.append(inst)
        return records
    return []


async def _collect_corporate_actions(
    market: Any, target_records: list[dict[str, Any]], start_ns: int | None, end_ns: int | None
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for rec in target_records:
        iid = rec["instrumentId"]
        sym = market.public.spelling(rec)
        doc = await in_worker(market.actions.read, iid)
        for row in (doc or {}).get("rows") or []:
            ak = row.get("kind")
            if ak == "factor":
                continue
            ex_ns = int(row["exDate"])
            if (start_ns is not None and ex_ns < start_ns) or (end_ns is not None and ex_ns > end_ns):
                continue
            is_div = ak == "cash_dividend"
            amt, rat = row.get("amount"), row.get("ratio")
            ccy = row.get("currency") or rec.get("currency")
            title = (
                t("Dividend {amount} {currency}", amount=amt, currency=ccy).strip()
                if is_div and ccy
                else t("Dividend {amount}", amount=amt)
                if is_div
                else t("Split {ratio}:1", ratio=rat)
            )
            items.append({
                "id": _stable_id("actions", f"{iid}:{ex_ns}:{ak}:{amt or rat}"),
                "kind": "action",
                "mark": "D" if is_div else "S",
                "provider": row.get("sourceId") or doc.get("source") or "market",
                "title": title,
                "summary": "",
                "time": iso_of_ns(ex_ns),
                "timeNs": ex_ns,
                "importance": 2,
                "instrumentId": iid,
                "symbol": sym,
                "details": {
                    "actionKind": ak,
                    "exDate": iso_of_ns(ex_ns)[:10],
                    **({"amount": amt} if amt is not None else {}),
                    **({"ratio": rat} if rat is not None else {}),
                    **({"currency": ccy} if ccy else {}),
                    **({"recordDate": iso_of_ns(int(row["recordDate"]))[:10]} if row.get("recordDate") else {}),
                    **({"payDate": iso_of_ns(int(row["payDate"]))[:10]} if row.get("payDate") else {}),
                },
            })
    return items


async def _collect_macro_events(
    service: Any,
    request: dict[str, Any],
    lang: str,
    macro_kinds: list[str],
    target_records: list[dict[str, Any]],
    start_ns: int | None,
    end_ns: int | None,
    min_imp: int,
) -> list[dict[str, Any]]:
    if start_ns is not None and lang.lower().startswith("zh") and service._can_refresh(service.wscn_calendar_url):
        now_t = now_ns()
        if start_ns < now_t - 2 * DAY_NS:
            now_s = int(now_t // NS)
            req_start_s = max(int(start_ns // NS), now_s - 60 * 86400)
            req_end_s = min(int(end_ns // NS) if end_ns is not None else now_s, now_s + 2 * 86400)
            if req_start_s < req_end_s and not service._wscn_span_covered(req_start_s, req_end_s):
                try:
                    await asyncio.wait_for(service.fetch_wscn_calendar(req_start_s, req_end_s), timeout=8.0)
                    service._record_wscn_span(req_start_s, req_end_s)
                except (MarketError, OSError, TimeoutError, ValueError):
                    pass
    macro_min = max(min_imp, 3 if (target_records and request.get("intradayMacroOnly")) else min_imp)
    allowed_countries = service._macro_countries_for_records(target_records)
    found_macro = await in_worker(
        service.store.query,
        kinds=macro_kinds,
        start_ns=start_ns,
        end_ns=end_ns,
        min_importance=macro_min,
        exclude_providers=service.excluded_calendar_providers(lang),
        limit=300,
    )
    out: list[dict[str, Any]] = []
    for ev in found_macro:
        meta = ev.get("meta") or {}
        has_figs = any(ev.get(k) is not None for k in ("actual", "forecast", "previous"))
        if meta.get("nonMacro") or is_non_macro_calendar_event(
            ev["title"],
            impact=str(meta.get("impact") or ""),
            calendar_type=str(meta.get("calendarType") or ""),
            has_figures=has_figs,
        ):
            continue
        if not service._event_matches_countries(ev, allowed_countries):
            continue
        out.append(service._format_public_event(ev, ui_language=lang))
    return out


def _paginate_events(items: list[dict[str, Any]], request: dict[str, Any]) -> dict[str, Any]:
    start_idx = offset(request)
    limit = min(int(request.get("limit") or 100), 500)
    page_items: list[dict[str, Any]] = []
    result: dict[str, Any] = {"events": page_items, "total": len(items), "nextCursor": None}
    for it in items[start_idx:start_idx + limit]:
        page_items.append(it)
        if not fits({**result, "nextCursor": str(start_idx + len(page_items))}):
            page_items.pop()
            if not page_items:
                raise MarketError("too_large", t("Event record exceeds page size"))
            break
    end_idx = start_idx + len(page_items)
    result["nextCursor"] = str(end_idx) if end_idx < len(items) else None
    return result


async def read_events(service: Any, request: dict[str, Any], workspace_id: str | None = None) -> dict[str, Any]:
    """Public ``market.read_events`` handler for Chart K-line bottom marks & AI queries."""
    lang = str(request.get("language") or active_language())
    kinds_req = list(request.get("kinds") or ["actions", "earnings", "filings", "news", "macro", "central_bank"])
    min_imp = int(request.get("minImportance") or 1)
    start_ns = instant(request.get("start"), "24_7") if request.get("start") else None
    end_ns = instant(request.get("end"), "24_7", inclusive_end=True) if request.get("end") else None

    target_records = await _resolve_event_targets(service.market, request, workspace_id)
    target_ids = [r["instrumentId"] for r in target_records] if target_records else None
    target_coins = list({str(r["base"]).upper() for r in target_records if r.get("base")}) if target_records else None
    items: list[dict[str, Any]] = []

    if "actions" in kinds_req and target_records:
        items.extend(await _collect_corporate_actions(service.market, target_records, start_ns, end_ns))

    db_kinds_inst: list[str] = []
    if "earnings" in kinds_req:
        db_kinds_inst.append("earnings")
    if "filings" in kinds_req or "filing" in kinds_req:
        db_kinds_inst.append("filing")
    if "news" in kinds_req:
        db_kinds_inst.append("news")

    if db_kinds_inst:
        switches = await in_worker(service.store.provider_switches, lang)
        disabled_flash = [s["id"] for s in switches if not s["enabled"]]
        found_inst = await in_worker(
            service.store.query,
            kinds=db_kinds_inst,
            instrument_ids=target_ids,
            coins=target_coins,
            start_ns=start_ns,
            end_ns=end_ns,
            min_importance=min_imp,
            exclude_providers=disabled_flash or None,
            limit=500,
        )
        for ev in found_inst:
            items.append(service._format_public_event(ev, ui_language=lang))

    if "earnings" in kinds_req and target_records:
        as_of_ns = instant(request.get("asOf"), "24_7", inclusive_end=True) if request.get("asOf") else now_ns()
        await in_worker(service._enrich_and_synthesize_earnings, target_records, items, start_ns, end_ns, as_of_ns)

    macro_kinds = [k for k in ("macro", "central_bank") if k in kinds_req]
    if macro_kinds:
        items.extend(await _collect_macro_events(service, request, lang, macro_kinds, target_records, start_ns, end_ns, min_imp))

    if macro_kinds or "earnings" in kinds_req:
        await service.refresh_calendar_if_stale(ui_language=lang, wait=False)
    if "filings" in kinds_req and target_records:
        for rec in target_records[:3]:
            await service.refresh_instrument_filings_if_stale(rec, wait=False)

    items.sort(key=lambda x: (x["timeNs"], x["id"]), reverse=True)
    for it in items:
        it.pop("timeNs", None)
    return _paginate_events(items, request)
