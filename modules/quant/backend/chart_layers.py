"""Chart layer dispatcher keyed by object ``kind`` + non-stock ``chartAdjustment`` normalization.

Wave 2 extension points:
- ``modules/quant/backend/strategy_chart_layer.py`` (owned by B2a)
- ``modules/quant/backend/signal_chart_layer.py``   (owned by B2b)
"""
from __future__ import annotations

from typing import Any

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from . import ai_views, public_pages

VALID_ADJUSTMENTS = ("raw", "split", "split_dividend")
STOCK_ASSET_CLASSES = frozenset({"equity", "fund", "etf", "stock"})


def resolve_chart_adjustment(
    requested: str | None,
    asset_class: str | None,
) -> tuple[str, bool, str | None]:
    """Resolve effective Chart ``adjustment`` matching Chart's ``matchesLayer`` contract.

    - Stocks (`equity`/`etf`/`stock`): default ``"split_dividend"`` when ``requested is None``;
      explicit value preserved as-is.
    - Non-stocks (crypto, fx, futures, etc.): default ``"raw"`` when ``requested is None``;
      if an explicit non-raw value (`"split"` or `"split_dividend"`) was passed, normalize to
      ``"raw"`` AND return ``(adjustment="raw", normalized=True, note=...)`` so callers never
      suffer silent ``matchesLayer`` mismatch.
    """
    if requested is not None and requested not in VALID_ADJUSTMENTS:
        raise ContractError(
            "invalid_input",
            t("chartAdjustment must be one of: raw, split, split_dividend."),
        )

    is_stock = (asset_class or "").lower() in STOCK_ASSET_CLASSES
    if is_stock:
        effective = requested if requested is not None else "split_dividend"
        return effective, False, None

    if requested is None or requested == "raw":
        return "raw", False, None

    return (
        "raw",
        True,
        t(
            "Non-stock instruments render on raw prices; chartAdjustment '{requested}' was normalized to 'raw'.",
            requested=requested,
        ),
    )


async def build_chart_layer(run: dict[str, Any], args: dict[str, Any], services: Any) -> dict[str, Any]:
    """Dispatch chart layer construction by ``run['objectKind']``."""
    kind = run.get("objectKind")
    if kind == "strategy":
        from .strategy_chart_layer import build_strategy_chart_layer

        return await build_strategy_chart_layer(run, args, services)
    if kind == "signal":
        from .signal_chart_layer import build_signal_chart_layer

        return await build_signal_chart_layer(run, args, services)
    raise ContractError("invalid_input", t("Chart layers are only available for strategy and signal runs."))

def instrument_for(run, requested):
    instruments = (run.get("symbols") or {}).get("instruments") or []
    if not instruments:
        raise ContractError("not_found", t("No instruments are recorded for this run."))
    if requested is None:
        return instruments[0]
    exact = [item for item in instruments if requested == item["instrumentId"]]
    matches = exact or [item for item in instruments if requested in
                        (item.get("symbol"), item.get("column"), item.get("displaySymbol"))]
    if len(matches) != 1:
        raise ContractError("invalid_input", t("Choose a unique instrument from this run."))
    return matches[0]


async def project_chart(response, args, ctx):
    """Give Chart an intact public ResearchLayer or its complete FileRef, never sampled points."""
    data = response["data"]
    if data["truncated"]:
        raise ContractError("unavailable", t("The complete chart layer is unavailable."))
    layer = data["layer"]
    if ai_views.size(layer) > 12_000:
        ref = await public_pages.complete_json(ctx, layer, "research-layer.json", budget=0)
        data["layer"] = ref["file"]
    instruments = data["instruments"]
    if instruments is None:
        return response
    def build(rows, more, total):
        return {**response, "data": {**data, "instruments": rows, "instrumentCount": total,
                                     "nextCursor": str(more) if more is not None else None}}
    return ai_views.page(instruments, public_pages.offset(args), build)
