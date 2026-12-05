"""Idempotent migration of legacy Chart watchlists and screens into Market (v0.2.282 -> v0.3.0)."""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

LOG = logging.getLogger("talyx.chart.migration")
MIGRATION_ID = "v030_market_objects"
RETRY_DELAYS = (0.3, 0.8, 2.0, 5.0, 10.0)

_PRICE_FORMULAS = {
    "close": "close",
    "open": "open",
    "high": "high",
    "low": "low",
    "volume": "volume",
    "hl2": "(high + low) / 2",
    "hlc3": "(high + low + close) / 3",
    "ohlc4": "(open + high + low + close) / 4",
}


def _describe_operand(operand: dict[str, Any] | None) -> str:
    if operand is None:
        return ""
    kind = operand.get("kind")
    if kind == "price":
        return str(operand.get("field", "close"))
    if kind == "value":
        return f"{operand['value']:g}"
    if kind == "indicator":
        defn = operand.get("definition") or {}
        name = defn.get("id") or operand.get("name") or "indicator"
        src = defn.get("source") or operand.get("source") or "builtin"
        params = operand.get("params") or {}
        args = ", ".join(f"{k}={v}" for k, v in sorted(params.items()))
        out = operand.get("output") or ""
        suffix = f".{out}" if out else ""
        prefix = f"user:{name}" if src == "user" else name
        return f"{prefix}({args}){suffix}"
    if kind == "alertcondition":
        defn = operand.get("definition") or {}
        return f"alertcondition({defn.get('id', '')}:{operand.get('condition', '')})"
    if kind == "drawing":
        return f"drawing({operand.get('chartId', '')}/{operand.get('drawingId', '')})"
    return str(operand)


def describe_condition(condition: dict[str, Any]) -> str:
    if not isinstance(condition, dict):
        return str(condition)
    left = _describe_operand(condition.get("left") if isinstance(condition.get("left"), dict) else None)
    op = condition.get("op", "")
    right = _describe_operand(condition.get("right") if isinstance(condition.get("right"), dict) else None)
    right2 = _describe_operand(condition.get("right2") if isinstance(condition.get("right2"), dict) else None)
    parts = [left, op]
    if right:
        parts.append(right)
    if right2:
        parts.append(right2)
    if condition.get("amount") is not None:
        parts.append(f"amount={condition['amount']:g}")
    if condition.get("bars") is not None:
        parts.append(f"bars={condition['bars']}")
    return " ".join(parts)


def _formula_operand(operand: dict[str, Any]) -> tuple[str | None, str | None]:
    """Convert one operand to a Market formula expression.

    Returns ``(expr, reason_if_not_convertible)``.
    """
    if not isinstance(operand, dict):
        return None, "invalid operand"
    kind = operand.get("kind")
    if kind == "price":
        field = str(operand.get("field", "close"))
        expr = _PRICE_FORMULAS.get(field)
        return (expr, None) if expr else (None, f"unsupported price field {field}")
    if kind == "value":
        val = operand.get("value")
        if val is None:
            return None, "missing constant value"
        return f"{val:g}", None
    if kind == "indicator":
        defn = operand.get("definition") or {}
        source = defn.get("source") or operand.get("source")
        ind_id = defn.get("id") or operand.get("name")
        if source != "builtin" or not ind_id:
            return None, f"custom indicator {ind_id or 'unknown'}"
        params = operand.get("params") or {}
        output = operand.get("output") or ""
        length = params.get("length", params.get("period"))
        raw_src = str(params.get("source") or "close")
        src = _PRICE_FORMULAS.get(raw_src)
        if ind_id == "atr":
            n = length if length is not None else 14
            return f"atr({n})", None
        if src is None:
            return None, f"unsupported price field {raw_src}"
        if ind_id in ("sma", "ema", "rma", "rsi"):
            n = length if length is not None else (14 if ind_id == "rsi" else 20)
            return f"{ind_id}({src}, {n})", None
        if ind_id == "stddev":
            n = length if length is not None else 20
            return f"stdev({src}, {n})", None
        if ind_id == "momentum":
            n = length if length is not None else 20
            return f"pct_change({src}, {n})", None
        if ind_id == "roc":
            n = length if length is not None else 9
            return f"(pct_change({src}, {n}) * 100)", None
        if ind_id == "macd":
            fast = params.get("fast", params.get("fastLength", 12))
            slow = params.get("slow", params.get("slowLength", 26))
            sig = params.get("signal", params.get("signalLength", 9))
            out_norm = output.lower()
            if out_norm in ("", "macd"):
                return f"macd({src}, {fast}, {slow}, {sig})", None
            if out_norm == "signal":
                return f"macd_signal({src}, {fast}, {slow}, {sig})", None
            if out_norm == "hist":
                return f"macd_hist({src}, {fast}, {slow}, {sig})", None
            return None, f"unsupported macd output {output}"
        if ind_id in ("boll", "bbands"):
            n = length if length is not None else 20
            mult = params.get("mult", params.get("stdDev", 2))
            out_norm = output.lower()
            if out_norm == "upper":
                return f"bb_upper({src}, {n}, {mult})", None
            if out_norm == "lower":
                return f"bb_lower({src}, {n}, {mult})", None
            if out_norm in ("", "basis", "middle", "mid"):
                return f"bb_mid({src}, {n}, {mult})", None
            return None, f"unsupported boll output {output}"
        return None, f"unsupported built-in indicator {ind_id}"
    return None, f"unsupported operand kind {kind}"


def _formula_condition(condition: dict[str, Any]) -> tuple[str | None, str | None]:
    if not isinstance(condition, dict):
        return None, "invalid condition"
    left = condition.get("left")
    if not isinstance(left, dict):
        return None, "missing left operand"
    op = condition.get("op")
    left_expr, reason = _formula_operand(left)
    if reason:
        return None, reason
    right = condition.get("right")
    right2 = condition.get("right2")
    right_expr = None
    if right is not None:
        right_expr, reason = _formula_operand(right)
        if reason:
            return None, reason
    right2_expr = None
    if right2 is not None:
        right2_expr, reason = _formula_operand(right2)
        if reason:
            return None, reason

    if op == "greater" and right_expr is not None:
        return f"({left_expr} > {right_expr})", None
    if op == "less" and right_expr is not None:
        return f"({left_expr} < {right_expr})", None
    if op == "crossing_up" and right_expr is not None:
        return f"cross_above({left_expr}, {right_expr})", None
    if op == "crossing_down" and right_expr is not None:
        return f"cross_below({left_expr}, {right_expr})", None
    if op == "crossing" and right_expr is not None:
        return f"(cross_above({left_expr}, {right_expr}) or cross_below({left_expr}, {right_expr}))", None
    if op == "inside_channel" and right_expr is not None and right2_expr is not None:
        return f"({left_expr} >= min({right_expr}, {right2_expr}) and {left_expr} <= max({right_expr}, {right2_expr}))", None
    if op == "outside_channel" and right_expr is not None and right2_expr is not None:
        return f"({left_expr} < min({right_expr}, {right2_expr}) or {left_expr} > max({right_expr}, {right2_expr}))", None
    amount = condition.get("amount")
    bars = condition.get("bars")
    if op == "moving_up" and amount is not None and bars is not None:
        return f"(({left_expr} - shift({left_expr}, {bars})) >= {amount:g})", None
    if op == "moving_down" and amount is not None and bars is not None:
        return f"((shift({left_expr}, {bars}) - {left_expr}) >= {amount:g})", None
    if op == "moving_up_percent" and amount is not None and bars is not None:
        return f"((({left_expr} / shift({left_expr}, {bars})) - 1) * 100 >= {amount:g})", None
    if op == "moving_down_percent" and amount is not None and bars is not None:
        return f"((1 - ({left_expr} / shift({left_expr}, {bars}))) * 100 >= {amount:g})", None
    return None, f"unsupported operator {op}"


def convert_legacy_screen(screen: dict[str, Any]) -> dict[str, Any]:
    """Convert a legacy Chart screen into a Market formula screen or draft."""
    if not isinstance(screen, dict):
        raise ValueError("legacy screen must be an object")
    screen_id = screen.get("id")
    name = screen.get("name")
    scope = screen.get("scope")
    if not isinstance(screen_id, str) or not screen_id.strip():
        raise ValueError("legacy screen missing id")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("legacy screen missing name")
    if not isinstance(scope, dict):
        raise ValueError("legacy screen missing scope")
    conditions = screen.get("conditions") or []
    if not isinstance(conditions, list):
        raise ValueError("legacy screen conditions must be a list")
    legacy_text = [describe_condition(cond) for cond in conditions]
    formulas: list[str] = []
    reasons: list[str] = []
    for cond in conditions:
        expr, reason = _formula_condition(cond)
        if reason or expr is None:
            reasons.append(reason or "unconvertible condition")
        else:
            formulas.append(expr)

    base = {
        "id": screen_id,
        "name": name,
        "revision": max(1, int(screen.get("revision", 1))),
        "scope": scope,
        "timeframe": screen.get("timeframe", "1d"),
        "conditions": conditions,
        "legacyConditions": legacy_text,
    }
    if not conditions:
        return {
            **base,
            "mode": "draft",
            "formula": None,
            "draftNote": t("Migrated from Chart as a draft because it has no conditions."),
        }
    if not reasons and formulas:
        return {
            **base,
            "mode": "formula",
            "formula": " and ".join(formulas),
            "draftNote": None,
        }
    return {
        **base,
        "mode": "draft",
        "formula": None,
        "draftNote": t(
            "Migrated from Chart as a draft because it uses custom indicators or unsupported conditions ({reasons}).",
            reasons="; ".join(dict.fromkeys(reasons)),
        ),
    }


def collect_legacy_objects(store) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Read legacy watchlists, seeded flags, and screens from Chart's SQLite store."""
    rows = store.db.execute(
        "SELECT kind, workspace, id, record FROM objects "
        "WHERE kind IN ('watchlist', 'seeded', 'screen') AND workspace IS NOT NULL "
        "ORDER BY rowid"
    ).fetchall()
    watchlists_by_ws: dict[str, list[dict[str, Any]]] = {}
    seeded_ws: set[str] = set()
    screens_by_ws: dict[str, list[dict[str, Any]]] = {}
    all_ws: list[str] = []
    seen_ws: set[str] = set()

    for kind, workspace, obj_id, raw in rows:
        if workspace not in seen_ws:
            seen_ws.add(workspace)
            all_ws.append(workspace)
        try:
            record = json.loads(raw)
        except (TypeError, ValueError) as exc:
            LOG.warning("Skipping corrupt legacy %s %s in workspace %s: %s", kind, obj_id, workspace, exc)
            continue
        if kind == "watchlist":
            value = record.get("value") if isinstance(record, dict) else None
            if isinstance(value, dict):
                watchlists_by_ws.setdefault(workspace, []).append(value)
            else:
                LOG.warning("Skipping malformed legacy watchlist %s in workspace %s", obj_id, workspace)
        elif kind == "seeded":
            seeded_ws.add(workspace)
        elif kind == "screen":
            try:
                value = record["value"] if isinstance(record, dict) else None
                converted = convert_legacy_screen(value)
            except (KeyError, TypeError, ValueError) as exc:
                LOG.warning("Skipping malformed legacy screen %s in workspace %s: %s", obj_id, workspace, exc)
                continue
            screens_by_ws.setdefault(workspace, []).append(converted)

    wl_payload = [
        {
            "workspaceId": ws,
            "seeded": ws in seeded_ws,
            "watchlists": watchlists_by_ws.get(ws, []),
        }
        for ws in all_ws
        if ws in watchlists_by_ws or ws in seeded_ws
    ]
    screen_payload = [
        {
            "workspaceId": ws,
            "screens": screens_by_ws[ws],
        }
        for ws in all_ws
        if ws in screens_by_ws
    ]
    return wl_payload, screen_payload


async def _migrate_screens(app, screen_payload: list[dict[str, Any]]) -> None:
    """Push converted screens to Market; if a batch fails validation, isolate and skip corrupt screens individually."""
    try:
        await app.ctx.call(
            "market.write_screen",
            {"operation": {"op": "migrate", "workspaces": screen_payload}},
        )
        return
    except ContractError as error:
        if error.code != "invalid_input":
            raise
        LOG.warning("Batch legacy screen migration rejected (%s); retrying per screen to skip corrupt rows", error.message)
    for ws_entry in screen_payload:
        ws_id = ws_entry["workspaceId"]
        for item in ws_entry.get("screens") or ():
            try:
                await app.ctx.call(
                    "market.write_screen",
                    {"operation": {"op": "migrate", "workspaces": [{"workspaceId": ws_id, "screens": [item]}]}},
                )
            except ContractError as item_err:
                if item_err.code == "invalid_input":
                    LOG.warning("Skipping invalid legacy screen %s in workspace %s: %s",
                                item.get("id"), ws_id, item_err.message)
                    continue
                raise


async def _migrate_watchlists(app, wl_payload: list[dict[str, Any]]) -> None:
    """Push legacy watchlists to Market; if batch validation rejects a corrupt row, isolate per watchlist and still mark done."""
    try:
        await app.ctx.call(
            "market.write_watchlist",
            {"operation": {"op": "migrate", "workspaces": wl_payload, "done": True}},
        )
        return
    except ContractError as error:
        if error.code != "invalid_input":
            raise
        LOG.warning("Batch legacy watchlist migration rejected (%s); retrying per watchlist to skip corrupt rows", error.message)
    for ws_entry in wl_payload:
        ws_id = ws_entry["workspaceId"]
        seeded = bool(ws_entry.get("seeded", False))
        wls = ws_entry.get("watchlists") or ()
        if not wls and seeded:
            try:
                await app.ctx.call(
                    "market.write_watchlist",
                    {"operation": {"op": "migrate", "workspaces": [{"workspaceId": ws_id, "seeded": True, "watchlists": []}], "done": False}},
                )
            except ContractError as seed_err:
                if seed_err.code == "invalid_input":
                    LOG.warning("Skipping invalid legacy seeded state in workspace %s: %s", ws_id, seed_err.message)
                else:
                    raise
        for item in wls:
            try:
                await app.ctx.call(
                    "market.write_watchlist",
                    {"operation": {"op": "migrate", "workspaces": [{"workspaceId": ws_id, "seeded": seeded, "watchlists": [item]}], "done": False}},
                )
            except ContractError as item_err:
                if item_err.code == "invalid_input":
                    LOG.warning("Skipping invalid legacy watchlist %s in workspace %s: %s",
                                item.get("id") if isinstance(item, dict) else "?", ws_id, item_err.message)
                    continue
                raise
    await app.ctx.call(
        "market.write_watchlist",
        {"operation": {"op": "migrate", "workspaces": [], "done": True}},
    )


TRANSIENT_MIGRATION_CODES = frozenset({
    "not_found",
    "unavailable",
    "provider_restarted",
    "timeout",
    "connection_lost",
    "rate_limited",
})


async def migrate_to_market(app) -> bool:
    """Idempotently push Chart's legacy watchlists and converted screens into Market."""
    if app.store.object("migration", MIGRATION_ID) is not None:
        return False
    wl_payload, screen_payload = collect_legacy_objects(app.store)
    try:
        await _migrate_watchlists(app, wl_payload)
        if screen_payload:
            await _migrate_screens(app, screen_payload)
    except ContractError as error:
        if error.code in TRANSIENT_MIGRATION_CODES:
            LOG.warning("Deferring watchlist/screen migration because Market returned transient error (%s): %s",
                        error.code, error.message)
            return False
        raise
    except (OSError, TimeoutError, ConnectionError) as error:
        LOG.warning("Deferring watchlist/screen migration due to transient transport error: %s", error)
        return False
    app.store.put_object("migration", {"id": MIGRATION_ID, "done": True}, None)
    return True


async def start_migration(app, *, delays: tuple[float, ...] = RETRY_DELAYS) -> bool:
    """Run legacy migration on startup; when Market is not ready yet, keep retrying in the background with backoff."""
    if app.store.object("migration", MIGRATION_ID) is not None:
        return False
    if await migrate_to_market(app):
        return True

    async def _retry() -> None:
        attempt = 0
        while True:
            delay = delays[min(attempt, len(delays) - 1)]
            await asyncio.sleep(delay)
            attempt += 1
            try:
                if await migrate_to_market(app):
                    LOG.info("Completed deferred Chart -> Market migration after %d retry attempt(s)", attempt)
                    return
                if app.store.object("migration", MIGRATION_ID) is not None:
                    return
            except asyncio.CancelledError:
                raise
            except ContractError as error:
                if error.code in TRANSIENT_MIGRATION_CODES:
                    LOG.warning("Deferred Chart -> Market migration transient failure (%s): %s; retrying",
                                error.code, error.message)
                    continue
                LOG.warning("Deferred Chart -> Market migration failed (%s): %s", error.code, error.message)
                return
            except (OSError, TimeoutError, ConnectionError) as error:
                LOG.warning("Deferred Chart -> Market migration transport failure: %s; retrying", error)
                continue

    app.migration_task = asyncio.create_task(_retry(), name="chart:migration")
    return False
