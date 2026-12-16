"""Preferences for new research objects only. Never applied to existing runs."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from pydantic import Field
from talyx_sdk.i18n import mark

from ..native.strategy_presets import DEFAULT_PRESET_ID, PRESETS

GROUP = "Defaults for new research"
BACKTEST = "Defaults for new backtests"
PRESET_KEYS = {"strategy": "defaultStrategy", "signal": "defaultSignal", "allocation": "defaultAllocation"}
RUN_KEYS = ("backtestMonths", "backtestCapital", "backtestFill")


def declare(module):
    module.setting("defaultStrategy", Literal[tuple(PRESETS)], DEFAULT_PRESET_ID,
                   title="Default strategy", group=GROUP, global_only=True,
                   description="Applies to new strategies, including Agent requests. Snapshot strategies need a signal and perpetual strategies need swaps.",
                   options={key: item["name"] for key, item in PRESETS.items()})
    module.setting("defaultSignal", Literal["original", "signal_momentum_20d", "signal_reversal_5d", "signal_lightgbm_alpha158"],
                   "original", title="Default signal", group=GROUP, global_only=True,
                   options={"original": "Built-in default", "signal_momentum_20d": "20-Day Momentum",
                            "signal_reversal_5d": "5-Day Short-Term Reversal", "signal_lightgbm_alpha158": "LightGBM Alpha158"})
    module.setting("defaultAllocation", Literal["original", "allocation_equal_risk", "allocation_hrp"],
                   "original", title="Default allocation", group=GROUP, global_only=True,
                   options={"original": "Built-in default", "allocation_equal_risk": "Risk Parity Core",
                            "allocation_hrp": "Hierarchical Risk Parity"})
    module.setting("backtestMonths", Literal[1, 3, 6, 12, 24, 36, 60, 120], 24,
                   title="Backtest period", group=BACKTEST, global_only=True,
                   description="Count back from creation time, ending at the latest available data. Explicit dates take precedence.",
                   options={"1": mark("1 month"), "3": mark("3 months"), "6": mark("6 months"), "12": mark("1 year"),
                            "24": mark("2 years"), "36": mark("3 years"), "60": mark("5 years"), "120": mark("10 years")})
    module.setting("backtestCapital", Annotated[float, Field(gt=0, allow_inf_nan=False)], 100000.0,
                   title="Starting capital", group=BACKTEST, global_only=True,
                   description="In the account currency. Press Enter or leave the field to save.")
    module.setting("backtestFill", Literal["nextOpen", "nextClose"], "nextOpen",
                   title="Order fill timing", group=BACKTEST, global_only=True,
                   options={"nextOpen": "Next bar open", "nextClose": "Next bar close"})


def months_back(months, now):
    # Match the existing monthsBack() UTC month rollover in the desktop client.
    year, month = divmod(now.year * 12 + now.month - 1 - months, 12)
    return (now.date().replace(year=year, month=month + 1, day=1) + timedelta(days=now.day - 1)).isoformat()


async def for_creation(ctx, args):
    kind = args["kind"]
    if kind not in PRESET_KEYS or any(args.get(k) for k in (
        "copyOf", "fromNotebook", "fromRun", "fromVersion", "code", "formula", "mode", "writeAsCode"
    )):
        return args
    key = PRESET_KEYS[kind]
    # Authored parameters, formulas and library bindings already define the project.
    choose = not any(args.get(k) for k in ("preset", "params", "libraryInputs", "universeCode"))
    if not choose and kind != "strategy":
        return args
    keys = [key] if choose else []
    if kind == "strategy":
        keys.extend(RUN_KEYS)
    response = await ctx.call("platform.settings.read", {"module": "quant", "workspaceId": "global", "keys": keys})
    values = {k: v["value"] for k, v in response["values"].items()}
    out = dict(args)
    preset = values.get(key)
    if choose and preset and preset != "original":
        out["preset"] = preset
    if kind == "strategy":
        data = args.get("data") or {}
        months = values["backtestMonths"]
        if months != 24 and not any(data.get(k) for k in ("since", "until", "start", "end", "freezeId")):
            out["data"] = {**data, "since": months_back(months, datetime.now(UTC)), "until": "latest"}
        run = dict(args.get("run") or {})
        if values["backtestCapital"] != 100000:
            run.setdefault("capital", values["backtestCapital"])
        # Persist even the engine default so Agent can verify it from the project alone.
        run.setdefault("fill", values["backtestFill"])
        out["run"] = run
    return out
