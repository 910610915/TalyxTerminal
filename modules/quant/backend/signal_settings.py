"""Signal parameters shared by editor, admission, preflight and the isolated worker."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from ..native import metrics as M
from ..native.signal_engine import (
    ALPHA158_NAMES,
    DEFAULT_ILLIQUID_PERCENTILE,
    DEFAULT_NEW_LISTING_DAYS,
    MIN_NAMES,
    normalize_return_clock,
)

ALGORITHMS = ("lightgbm", "xgboost", "catboost", "ridge", "lasso", "linear")


class Filters(BaseModel):
    halted: bool = True
    excludeSt: bool = True
    newListingDays: int = Field(DEFAULT_NEW_LISTING_DAYS, ge=0)
    illiquidPercentile: float = Field(DEFAULT_ILLIQUID_PERCENTILE, ge=0, le=1)


class Run(BaseModel):
    model_config = ConfigDict(extra="allow", allow_inf_nan=False)
    holding: int = Field(5, ge=1, le=250)
    delay: int = Field(1, ge=0, le=30)
    groups: int = Field(5, ge=2, le=20)
    costBps: float = Field(M.DEFAULT_TRADE_BPS, ge=0, le=500)
    borrowPct: float = Field(M.DEFAULT_BORROW_PCT, ge=0, le=100)
    portfolioMode: Literal["auto", "long_short", "long_only"] = "auto"
    includeFunding: bool = True
    includeStampDuty: bool = True
    enforcePriceLimits: bool = True
    extremes: Literal["mad3", "pct1", "none"] = "mad3"
    scale: Literal["none", "zscore", "rank"] = "zscore"
    neutralize: Literal["none", "industry", "size", "industry+size"] = "none"
    filters: Filters = Field(default_factory=Filters)


class Model(BaseModel):
    model_config = ConfigDict(extra="allow", allow_inf_nan=False)
    inputs: list[dict] = Field(default_factory=list)
    featureSet: Literal["alpha158", "alpha158+styles", "styles", "library"] = "alpha158"
    algorithm: str = "lightgbm"
    seed: int = Field(42, ge=0, le=999999)
    trainBars: int = Field(120, ge=5, le=5000)
    valBars: int = Field(30, ge=0, le=2000)
    testBars: int = Field(30, ge=1, le=2000)
    stepBars: int | None = Field(None, ge=1)
    expanding: bool = False
    onlyColumns: list[str] | None = None
    customFormulas: dict[str, str] | None = None
    labelFormula: str | None = None
    hyperparams: dict | None = None


class Combination(BaseModel):
    model_config = ConfigDict(extra="allow", allow_inf_nan=False)
    inputs: list[dict] = Field(default_factory=list)
    weighting: Literal["equal", "rolling_ic", "rolling_icir"] = "equal"
    window: int = Field(60, ge=2)
    minValidDays: int = Field(20, ge=1)
    negativeIc: Literal["allow_flip", "clip_zero"] = "allow_flip"
    minCoverage: float = Field(0.5, ge=0, le=1)
    postScale: Literal["none", "rank", "zscore"] = "none"


def resolve(settings, mode):
    from ..native.fundamentals import FILING_DATE_MODES, validate_raw_financials

    data = {"timeframe": "1d", "adjustment": "split_dividend", **(settings.get("data") or {})}
    if data["adjustment"] not in ("raw", "split", "split_dividend"):
        raise ContractError("invalid_input", t("Unknown price adjustment."))
    if data.get("filingDateMode") is not None and data["filingDateMode"] not in FILING_DATE_MODES:
        raise ContractError("invalid_input", t("Unsupported filingDateMode: {mode}", mode=data["filingDateMode"]))
    if data.get("rawFinancials") is not None:
        data["rawFinancials"] = validate_raw_financials(data["rawFinancials"])
    params = settings.get("params") or {}
    try:
        run = Run.model_validate(settings.get("run") or {}).model_dump()
        run.update(returnClock=normalize_return_clock(run.get("returnClock")), minNames=MIN_NAMES)
        if mode == "tabular_ml":
            model = Model.model_validate(params)
            if any(not item.get("versionId") for item in model.inputs):
                raise ContractError("invalid_input", t("Select a signal version for each input."))
            if model.algorithm not in ALGORITHMS:
                raise ContractError("invalid_input", t("Unknown signal model."))
            if model.onlyColumns is not None and (not model.onlyColumns or set(model.onlyColumns) - set(ALPHA158_NAMES)):
                raise ContractError("invalid_input", t("Select valid Alpha158 features."))
            params = model.model_dump(exclude_none=True)
        if mode == "multi_factor":
            mf = Combination.model_validate(params)
            if mf.weighting != "equal" and mf.window < mf.minValidDays:
                raise ContractError("invalid_input", t("The minimum sample count exceeds the rolling window."))
            if any(not item.get("versionId") for item in mf.inputs):
                raise ContractError("invalid_input", t("Select a signal version for each input."))
            params = mf.model_dump()
    except ValidationError as error:
        issue = error.errors()[0]
        raise ContractError("invalid_input", t("Invalid signal setting: {setting}", setting=".".join(map(str, issue["loc"])))) from error
    except ValueError as error:
        raise ContractError("invalid_input", str(error)) from error
    return {**settings, "mode": mode, "run": run, "params": params, "data": data}


def memory_bytes(settings, cells):
    params = settings.get("params") or {}
    width = len(settings.get("libraryInputs") or {})
    if settings["mode"] in ("multi_factor", "tabular_ml"):
        width += len(params.get("inputs") or [])
    if settings["mode"] == "tabular_ml":
        feature_set = params.get("featureSet", "alpha158")
        width += len(params.get("customFormulas") or {})
        if "alpha158" in feature_set:
            width += len(params.get("onlyColumns") or ALPHA158_NAMES)
        if "styles" in feature_set:
            width += 7
    # Float64 panels, masks, projections, the feature tensor and simultaneous fit/scale copies.
    return 256 * 1024**2 + cells * 8 * (80 + 4 * width)
