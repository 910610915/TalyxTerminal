"""Live recording panel views, stall/session detection, and capability-filtered start/stop."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from talyx_sdk.i18n import t

from .. import calendars, capabilities
from ..common import NS, MarketError, now_ns
from ..microstructure_parts import daily_store
from ..microstructure_parts.storage import trade_session_scope
from ..routing import in_worker
from .get_lists import active_member_rows, resolve_screen_matches

STALL_SECONDS: dict[str, int] = {
    "trades": 120,
    "order_book": 180,
}


def _parse_iso_ns(text: str | int | None) -> int | None:
    if not text:
        return None
    if isinstance(text, int):
        return text
    raw = str(text).strip()
    if raw.isdigit():
        return int(raw)
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return int(dt.timestamp() * NS)
    except ValueError:
        return None


def is_calendar_open(calendar_id: str | None, at_ns: int) -> bool:
    """True when ``at_ns`` falls inside an active trading session for ``calendar_id``."""
    cal = calendars.canonical(calendar_id or "24_7")
    if cal == calendars.CONTINUOUS:
        return True
    try:
        day = datetime.fromtimestamp(at_ns // NS, UTC).date()
        sess = calendars.sessions(cal, day - timedelta(days=1), day + timedelta(days=1))
        for item in (sess or {}).get("sessions") or ():
            open_ns = int(item["open"])
            close_ns = int(item["close"])
            if open_ns <= at_ns < close_ns:
                return True
        return False
    except (KeyError, ValueError, RuntimeError, OSError):
        # Unknown/offline calendar: fall back to weekday check rather than false-positive stall warning.
        dt = datetime.fromtimestamp(at_ns // NS, UTC)
        return dt.weekday() < 5


def list_recordings_enriched(market, *, now: int | None = None) -> list[dict[str, Any]]:
    """Enrich active recordings with real disk size, gaps, lastAt, marketOpen, and silent-stall status."""
    current_ns = now_ns() if now is None else now
    raw_list = market.microstructure.list_recordings()
    out: list[dict[str, Any]] = []
    for rec in raw_list:
        scope = str(rec.get("scope") or "instrument")
        kind = str(rec.get("kind") or "trades")
        inst = market.identity.record(rec["instrumentId"]) if (scope != "exchange" and rec.get("instrumentId")) else None
        cal_id = str((inst or {}).get("calendarId") or "24_7")
        market_open = True if scope == "exchange" else is_calendar_open(cal_id, current_ns)
        if kind == "liquidations":
            # Liquidations are sparse: liveness is determined by WebSocket connection state, never data silence.
            stalled = bool(rec.get("active") and not rec.get("connected", True))
        else:
            threshold_ns = STALL_SECONDS.get(kind, 120) * NS
            last_ns = _parse_iso_ns(rec.get("lastAt"))
            created_ns = _parse_iso_ns(rec.get("createdAt"))
            ref_ns = last_ns if last_ns is not None else created_ns
            stalled = bool(
                rec.get("active")
                and not rec.get("error")
                and market_open
                and ref_ns is not None
                and (current_ns - ref_ns) >= threshold_ns
            )
        rec_bytes = int(rec.get("bytes") or 0)
        if rec_bytes <= 0 and scope != "exchange" and rec.get("instrumentId"):
            from ..store import SeriesKey
            scope_str = trade_session_scope(inst or {"calendarId": cal_id})
            tf = "1m" if kind == "order_book" else None
            ptr = market.store.pointer(SeriesKey(rec["instrumentId"], kind, "last", scope_str, tf))
            if ptr:
                rec_bytes = int(ptr.get("bytes") or 0)
        out.append({
            **rec,
            "scope": scope,
            "venueId": rec.get("venue"),
            "connected": bool(rec.get("connected", rec.get("active") and not rec.get("error"))),
            "symbolsCount": int(rec.get("symbolsCount") or 0),
            "rows": int(rec.get("rows") or 0),
            "bytes": rec_bytes,
            "gaps": int(rec.get("gaps") or 0),
            "calendarId": cal_id,
            "marketOpen": market_open,
            "stalled": stalled,
        })
    return out


async def start_recording_panel(market, value: dict, workspace_id: str | None) -> dict[str, Any]:
    if value.get("scope") == "exchange":
        venue = str(value.get("venueId") or value.get("venue") or "").strip().lower()
        if not venue:
            raise MarketError("invalid_input", t("Give a venue for exchange-wide recording"))
        raw_orient = value.get("orientation")
        orientation = str(raw_orient).strip().lower() if raw_orient else None
        market_type = daily_store.normalize_exchange_market_type(
            venue,
            str(value.get("marketType") or "swap"),
            orientation=orientation,
        )
        kind = str(value.get("kind") or "liquidations").strip().lower()
        started = [await market.microstructure.start_exchange_recording(venue, market_type, kind=kind)]
        return {"started": started, "recordings": await in_worker(list_recordings_enriched, market)}
    kinds = [k for k in (value.get("kinds") or []) if k in ("trades", "order_book", "liquidations")]
    if not kinds:
        raise MarketError("invalid_input", t("Pick at least one kind to record"))
    symbols: list[str] = list(value.get("symbols") or [])
    if value.get("watchlistId"):
        wl = market.watchlists.get(value["watchlistId"])
        symbols.extend(
            member["instrument"]["instrumentId"]
            for section in wl["sections"]
            for member in section["members"]
        )
    if value.get("screenId") and workspace_id:
        matched = await resolve_screen_matches(market, str(value["screenId"]), workspace_id, limit=200)
        symbols.extend(matched)
    if value.get("indexSymbol"):
        idx_rec = await market.public.record(str(value["indexSymbol"]))
        doc = await in_worker(market.research.documents["members"].read, idx_rec["instrumentId"])
        for row in active_member_rows(doc):
            iid = row.get("instrumentId") or (
                await in_worker(market.identity.find_code, idx_rec["venueId"], str(row.get("code") or ""))
            )
            if iid:
                symbols.append(iid)
    if value.get("market"):
        mkt_val = str(value["market"])
        scope_arg: dict[str, Any] = {"kind": "market"}
        is_crypto, venue, mt_list = capabilities.parse_crypto_scope(mkt_val)
        if is_crypto:
            scope_arg["market"] = "crypto"
            if venue:
                scope_arg["venue"] = venue
            if mt_list:
                scope_arg["marketType"] = mt_list[0]
        else:
            scope_arg["market"] = mkt_val
        recs = await market.screener._resolve_scope(scope_arg, workspace_id)
        symbols.extend(r["instrumentId"] for r in recs[:200])
    if not symbols:
        raise MarketError("invalid_input", t("Pick at least one instrument to record"))

    started = []
    last_unsupported: MarketError | None = None
    for sym in list(dict.fromkeys(symbols))[:200]:
        record = await market.public.record(sym)
        # Filter strictly through the single source of truth (excludes TW, excludes MT5 non-real-trade CFDs, excludes CN order_book).
        inst_caps = await in_worker(capabilities.capabilities_for_instrument, market, record)
        allowed_rec = {r["id"] for r in inst_caps.get("recordKinds") or ()}
        for kind in kinds:
            if kind not in allowed_rec:
                last_unsupported = MarketError(
                    "unsupported",
                    t("{symbol} does not support live recording of {kind}", symbol=market.public.spelling(record), kind=kind),
                )
                continue
            try:
                started.append(await market.microstructure.start_recording(record, kind))
            except MarketError as exc:
                if exc.code == "unsupported":
                    last_unsupported = exc
                    continue
                raise
    if not started:
        raise last_unsupported or MarketError(
            "unsupported", t("None of the selected instruments support the requested recording kind")
        )
    return {"started": started, "recordings": await in_worker(list_recordings_enriched, market)}


async def stop_recording_panel(market, value: dict) -> dict[str, Any]:
    rec_id = value.get("id")
    if not rec_id and value.get("scope") == "exchange":
        venue = str(value.get("venueId") or value.get("venue") or "").strip().lower()
        raw_orient = value.get("orientation")
        orientation = str(raw_orient).strip().lower() if raw_orient else None
        mt = daily_store.normalize_exchange_market_type(
            venue,
            str(value.get("marketType") or "swap"),
            orientation=orientation,
        )
        kind = str(value.get("kind") or "liquidations").strip().lower()
        if venue:
            rec_id = f"venue__{venue}__{mt}__{kind}"
    if not rec_id:
        raise MarketError("invalid_input", t("Give a recording id"))
    await market.microstructure.stop_recording(str(rec_id))
    return {"stopped": True, "recordings": await in_worker(list_recordings_enriched, market)}
