"""Alert version-sync validation and periodic/on-demand health diagnostics.

Keeps TradingView-style immutable alert pinning accurate:
- validates latest indicator scripts (syntax, load errors with line number, output plot /
  ``alertcondition`` presence) BEFORE an alert is stopped or switched;
- inspects on-disk digests so edits from any editor (Chart editor, Developer, external) are
  surfaced as ``outdated``;
- diagnoses live feed status and indicator runtime/output readiness so alerts never appear
  falsely ``Active`` while disconnected, closed, history-only, or referencing missing outputs.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from .derived_native import is_derived_indicator, parse_derived_ref
from .orderflow import NATIVE_OUTPUTS, is_native_builtin
from .pine.indicators import ALERT_CONDITION, Catalog, Pins


def inspect_script_outputs(path: Path) -> tuple[set[str], bool]:
    """Return ``(plot_ids, has_dynamic_title)`` for every ``plot(...)`` call in ``path``."""
    try:
        tree = ast.parse(path.read_bytes())
    except (OSError, SyntaxError, ValueError):
        return set(), True
    outputs: set[str] = set()
    has_dynamic = False
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        call_name = func.id if isinstance(func, ast.Name) else (func.attr if isinstance(func, ast.Attribute) else None)
        if call_name != "plot":
            continue
        title_node = next((kw.value for kw in node.keywords if kw.arg == "title"),
                          node.args[1] if len(node.args) > 1 else None)
        if title_node is None:
            base = "Plot"
        elif isinstance(title_node, ast.Constant) and (title_node.value is None or isinstance(title_node.value, str)):
            base = "Plot" if title_node.value is None else title_node.value
        else:
            has_dynamic = True
            continue
        candidate = base
        counter = 0
        while candidate in outputs:
            candidate = f"{base} {counter}"
            counter += 1
        outputs.add(candidate)
    return outputs, has_dynamic


def _iter_indicator_operands(conditions: list[dict]):
    for condition in conditions:
        for side in ("left", "right", "right2"):
            operand = condition.get(side)
            if operand and operand.get("kind") in ("indicator", "alertcondition"):
                yield operand


_PYTHON_LOC_RE = re.compile(r"\s*\([^()]*,\s*line\s+\d+\)\s*$")
_PYTHON_EXC_PREFIX_RE = re.compile(r"^(?:SyntaxError|IndentationError|TabError|NameError|TypeError|ValueError|RuntimeError):\s*")


def _clean_load_error(raw: str) -> str:
    text = _PYTHON_EXC_PREFIX_RE.sub("", str(raw).strip())
    text = _PYTHON_LOC_RE.sub("", text).strip()
    return text or str(raw).strip()


async def validate_latest_indicators(catalog: Catalog, conditions: list[dict]) -> None:
    """Validate that every indicator referenced by ``conditions`` loads cleanly on disk and still
    exposes the referenced output plot or ``alertcondition``. Raises ``ContractError`` (including
    error line number when available) before any running alert is disturbed."""
    described_cache: dict[tuple[str, str], dict] = {}
    outputs_cache: dict[tuple[str, str], tuple[set[str], bool]] = {}

    for operand in _iter_indicator_operands(conditions):
        ref = operand["definition"]
        ref_key = (ref["source"], ref["id"])
        if is_derived_indicator(ref):
            parse_derived_ref(ref)
            if operand["kind"] == "alertcondition":
                raise ContractError(
                    "invalid_input",
                    t("External data indicators do not define alert conditions"),
                )
            if operand["output"] != "value":
                raise ContractError(
                    "invalid_input",
                    t("Indicator {name} no longer produces output '{output}'",
                      name=ref["id"], output=operand["output"]),
                )
            continue

        if is_native_builtin(ref):
            from .derivatives import derivative_reads_view

            if derivative_reads_view(ref, operand.get("params")):
                raise ContractError(
                    "unsupported",
                    t("{id} reads the chart's visible range, so it runs on charts only", id=ref["id"]),
                )
            entry = await catalog.describe(ref)
            if operand["kind"] == "alertcondition":
                cond = operand["condition"]
                if cond not in (entry.get("alertConditions") or ()):
                    raise ContractError(
                        "invalid_input",
                        t("Indicator {name} no longer defines alert condition '{condition}'",
                          name=ref["id"], condition=cond),
                    )
            else:
                expected = NATIVE_OUTPUTS.get(ref["id"])
                if expected is not None and operand["output"] not in expected:
                    raise ContractError(
                        "invalid_input",
                        t("Indicator {name} no longer produces output '{output}'",
                          name=ref["id"], output=operand["output"]),
                    )
            continue

        definition = catalog.definition(ref)
        if catalog.reads_view(definition):
            raise ContractError(
                "unsupported",
                t("{id} reads the chart's visible range, so it runs on charts only", id=ref["id"]),
            )
        if catalog.reads_signals(definition):
            raise ContractError(
                "unsupported",
                t("{id} reads external signals, so it runs on charts only", id=ref["id"]),
            )
        entry = described_cache.get(ref_key)
        if entry is None:
            entry = await catalog.describe(ref)
            described_cache[ref_key] = entry
        if entry.get("error"):
            line = entry.get("line")
            clean_err = _clean_load_error(entry["error"])
            if line is not None:
                msg = t("Indicator {name} failed to load on line {line}: {error}",
                        name=ref["id"], line=line, error=clean_err)
            else:
                msg = t("Indicator {name} failed to load: {error}", name=ref["id"], error=clean_err)
            raise ContractError(
                "invalid_input",
                msg,
                {"indicator": ref["id"], "line": line},
            )
        if operand["kind"] == "alertcondition":
            cond = operand["condition"]
            if cond not in (entry.get("alertConditions") or ()):
                raise ContractError(
                    "invalid_input",
                    t("Indicator {name} no longer defines alert condition '{condition}'",
                      name=ref["id"], condition=cond),
                )
        else:
            out_info = outputs_cache.get(ref_key)
            if out_info is None:
                out_info = inspect_script_outputs(definition.path)
                outputs_cache[ref_key] = out_info
            plot_ids, has_dynamic = out_info
            if not has_dynamic and operand["output"] not in plot_ids:
                raise ContractError(
                    "invalid_input",
                    t("Indicator {name} no longer produces output '{output}'",
                      name=ref["id"], output=operand["output"]),
                )


def _current_digest(pins: Pins, ref: dict, cache: dict[tuple[str, str], str | None]) -> str | None:
    if is_derived_indicator(ref):
        return f"derived:{ref['id']}"
    if is_native_builtin(ref):
        return f"native:{ref['id']}"
    ref_key = (ref["source"], ref["id"])
    if ref_key in cache:
        return cache[ref_key]
    try:
        current = pins.catalog.definition(ref)
        digest = current.digest
    except ContractError:
        digest = None
    cache[ref_key] = digest
    return digest


def compute_outdated_map(pins: Pins, alerts_with_pins: list[tuple[str, dict, dict[str, str]]], tap_key_fn) -> dict[str, bool]:
    """Compute ``alert_id -> outdated`` across many alerts while hashing each unique indicator at most once."""
    digest_cache: dict[tuple[str, str], str | None] = {}
    result: dict[str, bool] = {}
    for alert_id, alert, stored_pins in alerts_with_pins:
        if not stored_pins:
            continue
        outdated = False
        for operand in _iter_indicator_operands(alert.get("conditions") or ()):
            key = tap_key_fn(operand)
            pinned_digest = stored_pins.get(key)
            if pinned_digest is None:
                continue
            ref = operand["definition"]
            if is_native_builtin(ref) or is_derived_indicator(ref):
                continue
            current_digest = _current_digest(pins, ref, digest_cache)
            if current_digest is None or current_digest != pinned_digest:
                outdated = True
                break
        result[alert_id] = outdated
    return result


def check_alert_outdated(pins: Pins, alert: dict, stored_pins: dict[str, str], tap_key_fn) -> bool:
    """Re-hash every indicator operand of ``alert`` against its pinned digest on disk."""
    res = compute_outdated_map(pins, [(alert.get("id", ""), alert, stored_pins)], tap_key_fn)
    return res.get(alert.get("id", ""), False)


def diagnose_source(
    alert: dict,
    watchings: list,
    tap_key_fn=None,
    failed_members: dict[str, str] | None = None,
) -> tuple[str, dict | None]:
    """Inspect all running ``Watching`` feeds and indicator ``Tap``s for an active alert.

    Returns ``("pause", reason_dict)`` when the alert must pause (source failed or stream ended),
    or ``("source", source_dict | None)`` for non-terminal diagnostic banners while active.
    """
    is_watchlist = (alert.get("target") or {}).get("kind") == "watchlist"
    failed_map = dict(failed_members or {})
    if not watchings:
        if failed_map:
            first_msg = next(iter(failed_map.values()))
            return "pause", {"code": "source_failed", "message": first_msg or t("That didn't go through")}
        return "source", None

    # 1. Terminal feed failure or unexpected clean EOF pauses single-series alerts, or degrades watchlist alerts locally.
    healthy_watchings: list = []
    first_feed_error: str | None = None
    for watching in watchings:
        feed = watching.watch.feed
        status = feed.status
        err_msg: str | None = None
        if status is not None and status["state"] == "failed":
            problem = status.get("problem") or {}
            err_msg = problem.get("message") or t("That didn't go through")
        elif (getattr(feed, "is_ended", False) or getattr(feed, "_ended", False)) and not getattr(feed, "_closed", False):
            err_msg = t("Market data stream ended unexpectedly")
        if err_msg is not None:
            if not is_watchlist:
                return "pause", {"code": "source_failed", "message": err_msg}
            first_feed_error = first_feed_error or err_msg
            sym = watching.member.get("displaySymbol") or watching.member.get("instrumentId") or "?"
            failed_map[sym] = err_msg
        else:
            healthy_watchings.append(watching)

    if is_watchlist and not healthy_watchings:
        return "pause", {
            "code": "source_failed",
            "message": first_feed_error or next(iter(failed_map.values()), t("That didn't go through")),
        }

    # 2. Non-live feed states (ordered by severity).
    by_state: dict[str, dict] = {}
    for watching in healthy_watchings:
        status = watching.watch.feed.status
        if status is not None and status["state"] not in by_state:
            by_state[status["state"]] = status

    if failed_map:
        count = len(failed_map)
        sample = ", ".join(list(failed_map)[:3])
        return "source", {
            "code": "partial_source_failed",
            "message": t("{count} symbol(s) unavailable ({symbols})", count=count, symbols=sample),
        }

    if "recovering" in by_state:
        problem = by_state["recovering"].get("problem") or {}
        return "source", {
            "code": "recovering",
            "message": problem.get("message") or t("Market is recovering the data"),
            **({"detail": problem.get("code")} if problem.get("code") else {}),
        }
    if "connecting" in by_state:
        problem = by_state["connecting"].get("problem") or {}
        return "source", {
            "code": "connecting",
            "message": problem.get("message") or t("Connecting to market data…"),
            **({"detail": problem.get("code")} if problem.get("code") else {}),
        }
    if "history_only" in by_state:
        problem = by_state["history_only"].get("problem") or {}
        return "source", {
            "code": "history_only",
            "message": problem.get("message") or t("History only — no live updates"),
        }
    if "market_closed" in by_state:
        problem = by_state["market_closed"].get("problem") or {}
        return "source", {
            "code": "market_closed",
            "message": problem.get("message") or t("Market is closed"),
        }

    # 3. Indicator runtime readiness / transient worker restart / missing output checks (across EVERY operand).
    operands = list(_iter_indicator_operands(alert.get("conditions") or ()))
    for watching in healthy_watchings:
        for tap in watching.taps.values():
            if getattr(tap, "restarting", False):
                return "source", {
                    "code": "worker_restarted",
                    "message": t("The indicator process stopped; it is starting again."),
                }
        if tap_key_fn is not None and operands:
            checks = [(watching.taps.get(tap_key_fn(op)), op) for op in operands]
        else:
            checks = [(tap, tap.operand) for tap in watching.taps.values()]
        for tap, operand in checks:
            if tap is None or not tap.ready:
                continue
            if operand["kind"] == "alertcondition":
                expected_key = ALERT_CONDITION + operand["condition"]
                if expected_key not in tap.values:
                    return "source", {
                        "code": "missing_output",
                        "message": t("Indicator {name} does not produce alert condition '{condition}'",
                                     name=operand["definition"]["id"], condition=operand["condition"]),
                    }
            elif operand["kind"] == "indicator":
                output = operand["output"]
                meta_ids = getattr(tap, "meta_ids", None)
                if output not in tap.values and (meta_ids is None or output not in meta_ids):
                    return "source", {
                        "code": "missing_output",
                        "message": t("Indicator {name} does not produce output '{output}'",
                                     name=operand["definition"]["id"], output=output),
                    }

    return "source", None
