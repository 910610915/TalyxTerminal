"""AI-budgeted projection helpers for strategy runs, 14-section reports, and tables."""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from .ai_views import BUDGET, CAPS, data_of, fit_cap, head, size

FIGURE_KEYS = frozenset({"figure", "figures", "capacityFigure"})


def num(value: Any) -> Any:
    return float(f"{value:.6g}") if isinstance(value, float) else value


def when(moment: Any) -> Any:
    if not isinstance(moment, (int, float)) or isinstance(moment, bool):
        return moment
    found = datetime.fromtimestamp(float(moment) / 1000.0, tz=UTC)
    return found.strftime("%Y-%m-%d") if (found.hour, found.minute) == (0, 0) else found.strftime("%Y-%m-%d %H:%M")


def is_figure(value: Any) -> bool:
    return isinstance(value, dict) and isinstance(value.get("data"), list) and "layout" in value


def lean(value: Any, cap: int = 20) -> Any:
    """Strip chart figures, round floats to 6 significant digits, and cap long lists/strings."""
    if isinstance(value, dict):
        return {k: lean(v, cap) for k, v in value.items() if k not in FIGURE_KEYS and not is_figure(v)}
    if isinstance(value, list):
        if len(value) > cap:
            return {"first": [lean(item, cap) for item in value[:cap]], "count": len(value)}
        return [lean(item, cap) for item in value]
    if isinstance(value, str):
        return head(value, 400)
    return num(value)


def series_of(points: list[Any] | None) -> dict[str, Any]:
    kept = [
        (pt[0], pt[1])
        for pt in (points or [])
        if isinstance(pt, (list, tuple)) and len(pt) > 1 and isinstance(pt[1], (int, float))
    ]
    if not kept:
        return {"points": len(points or [])}
    low = min(kept, key=lambda p: p[1])
    high = max(kept, key=lambda p: p[1])
    return {
        "points": len(points or []),
        "from": when(kept[0][0]),
        "to": when(kept[-1][0]),
        "first": num(kept[0][1]),
        "last": num(kept[-1][1]),
        "low": [when(low[0]), num(low[1])],
        "high": [when(high[0]), num(high[1])],
    }


def compact_report_for_ai(report: dict[str, Any], *, budget: int = BUDGET) -> dict[str, Any]:
    """Trim a 14-section strategy report to fit strictly inside the AI response budget."""
    sections = report.get("sections") or {}
    base = {
        "toc": [item.get("id") for item in (report.get("toc") or [])],
        "stats": lean((report.get("work") or {}).get("stats") or {}, 50),
        "warnings": lean((report.get("work") or {}).get("warnings") or [], 20),
    }

    def _build(cap: int, names: list[str] | None = None) -> dict[str, Any]:
        out_sections: dict[str, Any] = {}
        for name, part in sections.items():
            if names is not None and name not in names:
                continue
            if name == "settings" and isinstance(part, dict):
                out_sections[name] = {
                    **lean({k: v for k, v in part.items() if k != "settings"}, cap),
                    "data": data_of((part.get("settings") or {}).get("data"), cap),
                }
            else:
                out_sections[name] = lean(part, cap)
        return {**base, "sections": out_sections}

    fitted = fit_cap(lambda cap: _build(cap), budget=budget)
    if fitted is not None and size(fitted) <= budget:
        return fitted

    kept: list[str] = []
    for name in sections:
        candidate = _build(CAPS[-1], [*kept, name])
        if size(candidate) <= budget:
            kept.append(name)
    return {
        **_build(CAPS[-1], kept),
        "notShown": [n for n in sections if n not in kept],
    }
