"""Catalog specifications, alert output declarations, and per-indicator digests for native derivatives indicators."""
from __future__ import annotations

import hashlib
from pathlib import Path

from talyx_sdk.i18n import mark, t

from ..pine.engine import Definition

_PARTS_DIR = Path(__file__).resolve().parent
_NATIVE_BASE_PATH = _PARTS_DIR / "native_base.py"

DERIVATIVES_SPECS: dict[str, dict] = {
    "open_interest": {
        "source": "builtin",
        "id": "open_interest",
        "title": mark("Open Interest"),
        "shortTitle": "OI",
        "description": mark(
            "Open interest of the contract or across all perpetual venues, in coin or quote currency."
        ),
        "category": mark("Derivatives"),
        "overlay": False,
        "visibleRange": False,
        "alertConditions": [],
        "inputs": [
            {"id": "scope", "title": mark("Scope"), "type": "enum", "default": "venue", "options": ["venue", "aggregated"]},
            {"id": "unit", "title": mark("Unit"), "type": "enum", "default": "auto", "options": ["auto", "coin", "usd"]},
            {"id": "up_color", "title": mark("Up color"), "type": "color", "default": "#26A69AFF"},
            {"id": "down_color", "title": mark("Down color"), "type": "color", "default": "#EF5350FF"},
        ],
        "error": None,
        "line": None,
    },
    "funding_rate": {
        "source": "builtin",
        "id": "funding_rate",
        "title": mark("Funding Rate"),
        "shortTitle": "Funding",
        "description": mark(
            "Settled perpetual funding rate of the contract or OI-weighted across venues, shown per interval, 8h, or annualized."
        ),
        "category": mark("Derivatives"),
        "overlay": False,
        "visibleRange": False,
        "alertConditions": [],
        "inputs": [
            {"id": "scope", "title": mark("Scope"), "type": "enum", "default": "venue", "options": ["venue", "aggregated"]},
            {"id": "display", "title": mark("Display"), "type": "enum", "default": "8h", "options": ["interval", "8h", "annual"]},
            {"id": "positive", "title": mark("Positive color"), "type": "color", "default": "#26A69AFF"},
            {"id": "negative", "title": mark("Negative color"), "type": "color", "default": "#EF5350FF"},
        ],
        "error": None,
        "line": None,
    },
    "liquidation_flow": {
        "source": "builtin",
        "id": "liquidation_flow",
        "title": mark("Liquidation Flow"),
        "shortTitle": "Liq Flow",
        "description": mark(
            "Short and long liquidation USD volume per bar with net liquidation line, for one venue or aggregated across venues."
        ),
        "category": mark("Derivatives"),
        "overlay": False,
        "visibleRange": False,
        "alertConditions": [],
        "inputs": [
            {"id": "scope", "title": mark("Scope"), "type": "enum", "default": "venue", "options": ["venue", "aggregated"]},
            {"id": "layout", "title": mark("Bar layout"), "type": "enum", "default": "mirrored", "options": ["mirrored", "stacked"]},
            {"id": "short_color", "title": mark("Short liquidations"), "type": "color", "default": "#26A69AFF"},
            {"id": "long_color", "title": mark("Long liquidations"), "type": "color", "default": "#EF5350FF"},
            {"id": "net_color", "title": mark("Net liquidations"), "type": "color", "default": "#2962FFFF"},
        ],
        "error": None,
        "line": None,
    },
    "realized_liquidations": {
        "source": "builtin",
        "id": "realized_liquidations",
        "title": mark("Realized Liquidations"),
        "shortTitle": "Liq Profile",
        "description": mark(
            "Price-level distribution of realized long and short liquidations built strictly from tick-level liquidation events."
        ),
        "category": mark("Derivatives"),
        "overlay": True,
        "visibleRange": True,
        "alertConditions": [],
        "inputs": [
            {"id": "rangeMode", "title": mark("Range"), "type": "enum", "default": "lookback_bars", "options": ["lookback_bars", "visible"]},
            {"id": "lookbackBars", "title": mark("Lookback bars"), "type": "int", "default": 200, "min": 20, "max": 2000},
            {"id": "rowCount", "title": mark("Rows"), "type": "int", "default": 60, "min": 10, "max": 200},
            {"id": "dock", "title": mark("Dock"), "type": "enum", "default": "left", "options": ["left", "right"]},
            {"id": "long_color", "title": mark("Long liquidations"), "type": "color", "default": "#EF5350B3"},
            {"id": "short_color", "title": mark("Short liquidations"), "type": "color", "default": "#26A69AB3"},
        ],
        "error": None,
        "line": None,
    },
    "liquidation_heatmap": {
        "source": "builtin",
        "id": "liquidation_heatmap",
        "title": mark("Liquidation Heatmap"),
        "shortTitle": "Liq Heat",
        "description": mark(
            "Estimated liquidation cluster heatmap derived from quantity-space open interest changes, leverage tiers, and price sweeps."
        ),
        "category": mark("Derivatives"),
        "overlay": True,
        "visibleRange": False,
        "alertConditions": [],
        "inputs": [
            {"id": "scope", "title": mark("Scope"), "type": "enum", "default": "venue", "options": ["venue", "aggregated"]},
            {"id": "lookback", "title": mark("Lookback"), "type": "enum", "default": "7d", "options": ["24h", "3d", "7d", "30d", "90d"]},
            {"id": "color_mode", "title": mark("Color mode"), "type": "enum", "default": "bipolar", "options": ["bipolar", "intensity"]},
            {"id": "mmr", "title": mark("Maintenance margin"), "type": "float", "default": 0.005, "min": 0.001, "max": 0.05, "step": 0.001},
        ],
        "error": None,
        "line": None,
    },
}

DERIVATIVES_OUTPUTS: dict[str, tuple[str, ...]] = {
    "open_interest": (
        "Open Interest (open)",
        "Open Interest (high)",
        "Open Interest (low)",
        "Open Interest (close)",
    ),
    "funding_rate": ("Funding rate",),
    "liquidation_flow": ("short_liq", "long_liq", "net_liq"),
    "realized_liquidations": (),
    "liquidation_heatmap": (),
}

_IMPL_FILES: dict[str, str] = {
    "open_interest": "open_interest.py",
    "funding_rate": "funding_rate.py",
    "liquidation_flow": "liquidation_flow.py",
    "realized_liquidations": "realized_liquidations.py",
    "liquidation_heatmap": "liquidation_heatmap.py",
}


def indicator_digest(indicator_id: str) -> str:
    """Per-indicator content digest hashing only shared base files and this indicator's module."""
    h = hashlib.sha256()
    impl = _PARTS_DIR / _IMPL_FILES[indicator_id]
    for path in (_NATIVE_BASE_PATH, _PARTS_DIR / "specs.py", _PARTS_DIR / "base.py", impl):
        if path.is_file():
            h.update(path.name.encode("utf-8") + b"\0" + path.read_bytes() + b"\0")
    return h.hexdigest()


def is_native_derivative(ref: dict) -> bool:
    return isinstance(ref, dict) and ref.get("source") == "builtin" and ref.get("id") in DERIVATIVES_SPECS


def derivative_refs() -> list[dict]:
    return [{"source": "builtin", "id": key} for key in DERIVATIVES_SPECS]


def derivative_definition(ref: dict) -> Definition:
    ind_id = ref["id"]
    impl_path = _PARTS_DIR / _IMPL_FILES[ind_id]
    return Definition(digest=f"native:{ind_id}:{indicator_digest(ind_id)[:16]}", path=impl_path)


def derivative_reads_view(ref: dict | Definition, params: dict | None = None) -> bool:
    """True when ``realized_liquidations`` runs in ``visible`` range mode."""
    if isinstance(ref, Definition):
        is_rl = ref.digest.startswith("native:realized_liquidations:")
    else:
        is_rl = isinstance(ref, dict) and ref.get("source") == "builtin" and ref.get("id") == "realized_liquidations"
    if not is_rl:
        return False
    return isinstance(params, dict) and str(params.get("rangeMode") or "lookback_bars") == "visible"


def derivative_catalog_entry(ref: dict) -> dict:
    spec = DERIVATIVES_SPECS[ref["id"]]
    inputs = [
        {
            **inp,
            "title": t(inp["title"]),
            **({"tooltip": t(inp["tooltip"])} if "tooltip" in inp else {}),
        }
        for inp in spec.get("inputs", [])
    ]
    return {
        **spec,
        "title": t(spec["title"]),
        "description": t(spec["description"]),
        "category": t(spec["category"]),
        "inputs": inputs,
        "digest": derivative_definition(ref).digest,
    }
