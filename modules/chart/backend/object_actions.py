"""Chart's public actions on workspace objects: alerts.

The AI-facing shapes name instruments by Market's symbol text and indicators by name; they are
translated to the wire models of ``wire.py`` and handed to the same ``Alerts`` methods the panel's
private routes call.
"""
from __future__ import annotations

from pydantic import ValidationError
from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from .actions import (
    decode_cursor,
    encode_cursor,
    fitted,
    indicator_ref,
    iso,
    ms_of,
    paged,
    resolve,
    symbol_of,
    workspace_of,
)
from .derived_native import is_derived_indicator
from .wire import AlertSpec


def validated(model, value: dict) -> dict:
    try:
        return model.model_validate(value).model_dump()
    except ValidationError as error:
        raise ContractError("invalid_input", "; ".join(
            f"{'.'.join(str(part) for part in item['loc'])}: {item['msg']}" for item in error.errors()[:5])) from None


# ── conditions (alerts and screens share them) ──


def operand_in(app, operand: dict | None, chart_id: str | None) -> dict | None:
    if operand is None:
        return None
    kind = operand.get("kind")
    if kind == "price":
        return {"kind": "price", "field": operand.get("field", "close")}
    if kind == "value":
        if "value" not in operand or operand["value"] is None:
            raise ContractError("invalid_input", t("A value operand needs a numeric value"))
        return {"kind": "value", "value": operand["value"]}
    if kind == "drawing":
        chart = operand.get("chartId") or chart_id
        if chart is None:
            raise ContractError("invalid_input", t("A drawing operand names its chartId"))
        if not operand.get("drawingId"):
            raise ContractError("invalid_input", t("A drawing operand names its drawingId"))
        return {"kind": "drawing", "chartId": chart, "drawingId": operand["drawingId"]}
    ref = indicator_ref(operand, app.catalog)
    if is_derived_indicator(ref):
        if kind == "alertcondition":
            raise ContractError("invalid_input", t("External data indicators support numeric conditions, not alertcondition"))
        output = operand.get("output") or "value"
        if output != "value":
            raise ContractError(
                "invalid_input",
                t("External data indicator {name} produces output 'value', not '{output}'", name=ref["id"], output=output),
            )
        return {"kind": "indicator", "definition": ref, "params": operand.get("params", {}), "output": output}
    if kind == "alertcondition":
        if not operand.get("condition"):
            raise ContractError("invalid_input", t("An alertcondition operand names its condition"))
        return {"kind": "alertcondition", "definition": ref, "params": operand.get("params", {}),
                "condition": operand["condition"]}
    if not operand.get("output"):
        raise ContractError("invalid_input", t("An indicator operand names its output"))
    return {"kind": "indicator", "definition": ref, "params": operand.get("params", {}), "output": operand["output"]}


def operand_out(operand: dict | None) -> dict | None:
    if operand is None or operand["kind"] not in ("indicator", "alertcondition"):
        return operand
    out = {key: value for key, value in operand.items() if key != "definition"}
    return {**out, "name": operand["definition"]["id"], "source": operand["definition"]["source"]}


def conditions_in(app, conditions: list[dict], chart_id: str | None) -> list[dict]:
    return [{**{key: value for key, value in condition.items() if key not in ("left", "right", "right2")},
             **{side: operand_in(app, condition.get(side), chart_id)
                for side in ("left", "right", "right2") if condition.get(side) is not None}}
            for condition in conditions]


def conditions_out(conditions: list[dict]) -> list[dict]:
    return [{key: operand_out(value) if key in ("left", "right", "right2") else value
             for key, value in condition.items() if value is not None} for condition in conditions]


# ── alerts ──


async def target_in(app, workspace: str, target: dict) -> dict:
    if target.get("chartId"):
        document = app.charts.entry(workspace, target["chartId"]).document
        return {"kind": "series", "instrument": document.instrument, "series": document.series,
                "chartId": target["chartId"]}
    if target.get("watchlistId"):
        if not target.get("timeframe"):
            raise ContractError("invalid_input", t("The alert target needs a symbol or watchlist and timeframe"))
        return {"kind": "watchlist", "watchlistId": target["watchlistId"], "timeframe": target["timeframe"]}
    if not target.get("symbol") or not target.get("timeframe"):
        raise ContractError("invalid_input", t("The alert target needs a symbol or watchlist and timeframe"))
    instrument = await resolve(app, target["symbol"])
    return {"kind": "series", "instrument": instrument,
            "series": app.market.default_series(instrument, target["timeframe"])}


def target_out(target: dict) -> dict:
    if target["kind"] == "watchlist":
        return {"watchlistId": target["watchlistId"], "timeframe": target["timeframe"]}
    return {"symbol": symbol_of(target["instrument"]), "timeframe": target["series"]["timeframe"],
            **({"chartId": target["chartId"]} if target.get("chartId") else {})}


def alert_out(alert: dict) -> dict:
    updated = alert.get("updatedAt")
    return {"id": alert["id"], "name": alert.get("name"), "state": alert["state"], "reason": alert.get("reason"),
            "source": alert.get("source"), "outdated": alert.get("outdated", False), "revision": alert["revision"],
            "target": target_out(alert["target"]), "conditions": conditions_out(alert["conditions"]),
            "frequency": alert["frequency"], "expiresAt": iso(alert.get("expiresAt")), "message": alert["message"],
            "channels": alert["channels"], "createdAt": iso(alert["createdAt"]),
            "updatedAt": iso(updated if updated is not None else alert["createdAt"]),
            "lastFiredAt": iso(alert.get("lastFiredAt")), "fireCount": alert.get("fireCount", 0)}


async def spec_in(app, workspace: str, value: dict) -> dict:
    target = await target_in(app, workspace, value["target"])
    spec = {"target": target, "conditions": conditions_in(app, value["conditions"], target.get("chartId")),
            **{key: value[key] for key in ("frequency", "message", "name", "channels") if key in value}}
    if "channels" not in spec:
        spec["channels"] = await app.effective_alert_channels(workspace)
    if value.get("expiresAt"):
        spec["expiresAt"] = ms_of(value["expiresAt"], "expiresAt")
    return validated(AlertSpec, spec)


async def read_alert(app, value: dict, call_ctx) -> dict:
    workspace = workspace_of(call_ctx)
    view = value["view"]
    if view == "list":
        alerts = sorted(app.alerts.all(workspace), key=lambda item: item["createdAt"])
        if value.get("state"):
            alerts = [item for item in alerts if item["state"] == value["state"]]
        return paged([alert_out(item) for item in alerts], value, 20, 100,
                     lambda page, cursor: {"view": "list", "alerts": page, "nextCursor": cursor})
    if view == "one":
        if not value.get("alertId"):
            raise ContractError("invalid_input", t("view=one needs alertId"))
        return {"view": "one", "alert": alert_out(app.alerts.get(workspace, value["alertId"]))}
    if value.get("alertId"):
        app.alerts.get(workspace, value["alertId"])
    before = decode_cursor(value.get("cursor")).get("before")
    log = app.alerts.log(workspace, value.get("alertId"), before, min(int(value.get("limit", 50)), 100))
    events = log["events"]

    def build(size: int) -> dict:
        page = events[:size]
        more = size < len(events) or log["next"] is not None
        return {"view": "log", "events": [{**event, "at": iso(event["at"]), "barTime": iso(event["barTime"])}
                                          for event in page],
                "nextCursor": encode_cursor({"before": page[-1]["at"]}) if more and page else None}
    return fitted(build, len(events))


async def write_alert(app, value: dict, call_ctx) -> dict:
    workspace = workspace_of(call_ctx)
    operation = value["operation"]
    op = operation["op"]
    if op == "create":
        return {"alert": alert_out(await app.alerts.create(workspace, await spec_in(app, workspace, operation)))}
    if op == "update":
        current = app.alerts.get(workspace, operation["alertId"])
        spec = {key: current[key] for key in AlertSpec.model_fields if key in current}
        for key in AlertSpec.model_fields:
            if key not in operation:
                continue
            value = operation[key]
            if value is None:
                spec.pop(key, None)
            elif key == "target":
                previous = target_out(current["target"])
                if value.get("chartId"):
                    target = {"chartId": value["chartId"]}
                    spec[key] = await target_in(app, workspace, target)
                elif value.get("watchlistId"):
                    target = {"watchlistId": value["watchlistId"], "timeframe": value.get("timeframe", previous.get("timeframe"))}
                    spec[key] = await target_in(app, workspace, target)
                elif current["target"]["kind"] == "series" and not value.get("symbol") and value.get("timeframe"):
                    # Preserve existing priceBasis, sessionScope, adjustment, adjustmentAnchor, importId, and chartId.
                    spec[key] = {
                        **current["target"],
                        "series": {**current["target"]["series"], "timeframe": value["timeframe"]},
                    }
                elif value.get("symbol") or "timeframe" in value:
                    if current["target"]["kind"] == "series":
                        previous["symbol"] = current["target"]["instrument"]["instrumentId"]
                    target = {**previous, **value}
                    target.pop("chartId", None)
                    if value.get("symbol"):
                        target.pop("watchlistId", None)
                    if not (target.get("timeframe") and (target.get("symbol") or target.get("watchlistId"))):
                        raise ContractError("invalid_input", t("The alert target needs a symbol or watchlist and timeframe"))
                    spec[key] = await target_in(app, workspace, target)
                else:
                    raise ContractError("invalid_input", t("The alert target needs a chart, watchlist or symbol"))
            elif key == "conditions":
                spec[key] = conditions_in(app, value, (spec.get("target") or {}).get("chartId"))
            elif key == "channels":
                spec[key] = {k: v for k, v in {**spec[key], **value}.items() if v is not None}
            else:
                spec[key] = ms_of(value, key) if key == "expiresAt" else value
        spec = validated(AlertSpec, spec)
        return {"alert": alert_out(await app.alerts.update(workspace, operation["alertId"], operation["revision"], spec))}
    if op == "update_latest":
        return {"alert": alert_out(await app.alerts.update_to_latest(workspace, operation["alertId"], operation["revision"]))}
    if op in ("pause", "resume"):
        state = "paused" if op == "pause" else "active"
        return {"alert": alert_out(app.alerts.set_state(workspace, operation["alertId"], operation["revision"], state))}
    if op == "clear_log":
        return app.alerts.clear_log(workspace, operation.get("firingId"))
    app.alerts.delete(workspace, operation["alertId"])
    return {"alert": None}


ACTIONS = (("read_alert", read_alert), ("write_alert", write_alert))
