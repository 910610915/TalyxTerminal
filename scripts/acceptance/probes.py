"""Generic declaration-driven acceptance probes driven by module contracts and runtime catalogs.

Strictly separates:
- ``run_contract_probes``: 100% generic platform-level check (zero hardcoded module names).
  Enumerates enabled modules from ``platform_modules_list`` and their ``public/contract.json``
  files, verifies invalid inputs return structured ``invalid_input`` errors (never crashes),
  and verifies zero-arg pure-read actions succeed without unhandled errors and stay within
  the AI 20,000-character response budget.
- ``run_catalog_sweep``: dynamic built-in asset verification (zero hardcoded indicator,
  preset, or strategy names). Reads Chart's built-in indicator catalog, Quant's preset
  catalog, and Market's official screener presets at runtime and verifies them offline.
"""

from __future__ import annotations

import json
import math
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from modules.market.backend.screener_parts.presets import OFFICIAL_PRESETS
from scripts.quant_scenario import Session

ROOT = Path(__file__).resolve().parents[2]
AI_ANSWER_LIMIT = 20_000


def _resolve_schema(schema: dict[str, Any], defs: dict[str, Any]) -> dict[str, Any]:
    """Resolve top-level $ref inside a contract JSON schema."""
    seen: set[str] = set()
    cur = schema
    while isinstance(cur, dict) and "$ref" in cur:
        ref = str(cur["$ref"])
        if ref in seen or not ref.startswith("#/$defs/"):
            break
        seen.add(ref)
        name = ref.split("/", 2)[-1]
        cur = defs.get(name, {})
    return cur if isinstance(cur, dict) else {}


def _load_module_contracts(enabled_modules: list[str]) -> dict[str, dict[str, Any]]:
    """Load public/contract.json for every enabled module dynamically."""
    contracts: dict[str, dict[str, Any]] = {}
    for mod_id in enabled_modules:
        path = ROOT / "modules" / mod_id / "public" / "contract.json"
        if path.is_file():
            contracts[mod_id] = json.loads(path.read_text(encoding="utf-8"))
    return contracts


async def _raw_tool_call(session: Session, tool: str, args: dict[str, Any]) -> tuple[bool, str, dict[str, Any] | None]:
    """Call an MCP tool and return (is_error, raw_text, parsed_json_or_none)."""
    result = await session.session.call_tool(tool, args)
    text = "".join(getattr(item, "text", "") for item in result.content)
    try:
        body = json.loads(text) if text else None
    except json.JSONDecodeError:
        body = None
    return bool(result.isError), text, body


async def run_contract_probes(port: int, workspace_id: str) -> dict[str, Any]:
    """Generic declaration-driven contract probes across all enabled modules (zero hardcoded module names)."""
    started = time.perf_counter()
    url = f"http://127.0.0.1:{port}/mcp/workspaces/{workspace_id}"
    session = Session(url, lambda _line: None)
    await session.connect()
    try:
        modules_list, _ = await session.call("platform_modules_list", {})
        enabled_modules = sorted(
            m["id"] for m in modules_list
            if m.get("enabled", True) and m.get("state") == "ready" and m.get("id") != "platform"
        )
        if not enabled_modules:
            raise RuntimeError(f"No ready modules discovered from platform_modules_list: {modules_list!r}")

        mcp_tools = await session.session.list_tools()
        live_tool_names = {tool.name for tool in mcp_tools.tools}
        contracts = _load_module_contracts(enabled_modules)

        negative_checked = 0
        cold_read_checked = 0
        oversized: list[dict[str, Any]] = []
        failures: list[dict[str, Any]] = []

        for mod_id, contract in contracts.items():
            defs = contract.get("$defs") or {}
            actions = contract.get("actions") or {}
            for action_name, spec in sorted(actions.items()):
                tool_name = f"{mod_id}_{action_name.replace('.', '_')}"
                if tool_name not in live_tool_names:
                    continue
                resolved = _resolve_schema(spec.get("input") or {}, defs)
                effects = list(spec.get("effects") or [])
                is_task = bool(spec.get("task"))

                # 1. Negative invalid-input probe: safe whenever unknown properties are forbidden or required fields exist.
                forbids_extra = resolved.get("additionalProperties") is False
                has_required = bool(resolved.get("required"))
                if forbids_extra or has_required:
                    is_err, raw_text, body = await _raw_tool_call(
                        session, tool_name, {"__talyx_acceptance_invalid_field__": 1}
                    )
                    negative_checked += 1
                    err_code = ((body or {}).get("error") or {}).get("code") if isinstance(body, dict) else None
                    if not is_err or err_code != "invalid_input":
                        failures.append({
                            "probe": "negative_invalid_input",
                            "tool": tool_name,
                            "isError": is_err,
                            "code": err_code,
                            "sample": raw_text[:240],
                        })

                # 2. Safe cold-start read-only probe: pure read, non-task, zero required fields.
                if effects == ["read"] and not is_task and not has_required:
                    is_err, raw_text, body = await _raw_tool_call(session, tool_name, {})
                    cold_read_checked += 1
                    if len(raw_text) > AI_ANSWER_LIMIT:
                        oversized.append({"tool": tool_name, "chars": len(raw_text)})
                    if is_err:
                        err_code = ((body or {}).get("error") or {}).get("code") if isinstance(body, dict) else None
                        # Actions with mutually-exclusive optional inputs legitimately return invalid_input on {}.
                        if err_code not in {"invalid_input", "not_found", "unavailable"}:
                            failures.append({
                                "probe": "cold_read",
                                "tool": tool_name,
                                "code": err_code,
                                "sample": raw_text[:240],
                            })

        if negative_checked == 0 or cold_read_checked == 0:
            raise RuntimeError(
                f"Contract probes did not cover actions (negative={negative_checked}, coldRead={cold_read_checked})"
            )
        if oversized:
            raise RuntimeError(f"Actions exceeded AI {AI_ANSWER_LIMIT}-char answer budget: {oversized}")
        if failures:
            raise RuntimeError(f"Contract probe failures ({len(failures)}): {failures[:10]}")

        return {
            "ms": int((time.perf_counter() - started) * 1000),
            "enabledModules": enabled_modules,
            "negativeChecked": negative_checked,
            "coldReadChecked": cold_read_checked,
        }
    finally:
        await session.close()


async def run_catalog_sweep(port: int, workspace_id: str, expected: dict[str, Any]) -> dict[str, Any]:
    """Dynamically enumerate and verify built-in Chart indicators, Quant presets, and Market screener presets."""
    started = time.perf_counter()
    url = f"http://127.0.0.1:{port}/mcp/workspaces/{workspace_id}"
    session = Session(url, lambda _line: None)
    await session.connect()
    try:
        # 1. Chart built-in indicators: dynamically paginate full builtin catalog and compute on seeded offline bars.
        builtin_indicators: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            req: dict[str, Any] = {"view": "list", "source": "builtin"}
            if cursor:
                req["cursor"] = cursor
            page, _ = await session.call("chart_read_indicator", req)
            builtin_indicators.extend(page.get("indicators") or [])
            cursor = page.get("nextCursor")
            if not cursor:
                break
        if not builtin_indicators:
            raise RuntimeError("Chart builtin indicator catalog returned 0 items")

        current_year = datetime.now(UTC).year
        computed_with_values = 0
        expected_aux_errors: list[str] = []
        unexpected_indicator_errors: list[dict[str, Any]] = []
        async def _eval_indicator_group(group: list[dict[str, Any]]) -> None:
            nonlocal computed_with_values
            is_err, raw_text, res = await _raw_tool_call(
                session,
                "chart_read_data",
                {
                    "symbol": "binance:BTCUSDT",
                    "timeframe": "1d",
                    "indicators": [{"name": item["name"]} for item in group],
                    "limit": 10,
                },
            )
            if is_err:
                err_code = ((res or {}).get("error") or {}).get("code") if isinstance(res, dict) else None
                err_msg = ((res or {}).get("error") or {}).get("message") if isinstance(res, dict) else raw_text[:200]
                if len(group) > 1 and err_code in {"unsupported", "unavailable", "too_large"}:
                    for single in group:
                        await _eval_indicator_group([single])
                    return
                if err_code == "unsupported":
                    expected_aux_errors.append(f"{group[0]['name']}: {err_msg}")
                    return
                raise RuntimeError(f"chart_read_data failed for {[i['name'] for i in group]}: {raw_text[:300]}")

            assert isinstance(res, dict)
            columns = [c["name"] if isinstance(c, dict) else str(c) for c in (res.get("columns") or [])]
            rows = res.get("rows") or []
            if not rows:
                raise RuntimeError("chart_read_data returned 0 rows for seeded binance:BTCUSDT")
            if "time" in columns:
                t_idx = columns.index("time")
                for row in (rows[0], rows[-1]):
                    dt = datetime.fromisoformat(str(row[t_idx]).replace("Z", "+00:00"))
                    if dt.year < 2020 or dt.year > current_year + 1:
                        raise RuntimeError(f"Suspicious bar timestamp year in chart_read_data: {row[t_idx]}")

            for ind in res.get("indicators") or []:
                name = ind.get("name") or ind.get("id")
                err = ind.get("error")
                if err:
                    err_text = str(err)
                    if any(tok in err_text.lower() for tok in (
                        "syntaxerror", "nameerror", "typeerror", "attributeerror", "traceback", "crashed"
                    )):
                        unexpected_indicator_errors.append({"name": name, "error": err_text[:240]})
                    else:
                        expected_aux_errors.append(f"{name}: {err_text[:80]}")
                    continue
                outputs = ind.get("outputs") or {}
                out_keys = list(outputs.keys()) if isinstance(outputs, dict) else list(outputs)
                ind_id = ind.get("id")
                has_finite = False
                for out_col in out_keys:
                    col_name = out_col if out_col in columns else f"{ind_id}.{out_col}"
                    if col_name in columns:
                        c_idx = columns.index(col_name)
                        if any(
                            isinstance(r[c_idx], (int, float)) and math.isfinite(r[c_idx])
                            for r in rows
                        ):
                            has_finite = True
                            break
                if has_finite:
                    computed_with_values += 1

        batch_size = 6
        for idx in range(0, len(builtin_indicators), batch_size):
            await _eval_indicator_group(builtin_indicators[idx : idx + batch_size])

        if unexpected_indicator_errors:
            raise RuntimeError(f"Built-in Chart indicator crashes/errors: {unexpected_indicator_errors}")
        min_expected = max(1, int(len(builtin_indicators) * 0.7))
        if computed_with_values < min_expected:
            raise RuntimeError(
                f"Too few built-in Chart indicators produced finite outputs: {computed_with_values}/{len(builtin_indicators)}"
            )

        # Verify representative overlay + oscillator creation via chart_write_chart and read-back.
        first_overlay = next((i["name"] for i in builtin_indicators if i.get("overlay")), None)
        first_osc = next((i["name"] for i in builtin_indicators if not i.get("overlay")), None)
        created_inds = [{"name": n} for n in (first_overlay, first_osc) if n]
        created_chart, _ = await session.call(
            "chart_write_chart",
            {
                "operation": {
                    "op": "create",
                    "symbol": "binance:BTCUSDT",
                    "timeframe": "1d",
                    "indicators": created_inds,
                }
            },
        )
        if not created_chart.get("chartId") or not created_chart.get("openTarget"):
            raise RuntimeError(f"chart_write_chart create missing chartId/openTarget: {created_chart!r}")
        read_back, _ = await session.call("chart_read_chart", {"view": "one", "chartId": created_chart["chartId"]})
        if len(read_back.get("indicators") or []) != len(created_inds):
            raise RuntimeError(f"chart_read_chart indicator count mismatch after create: {read_back!r}")

        # 2. Quant presets: dynamically enumerate and verify strategy presets instantiate and pass code validation.
        presets_res, _ = await session.call("quant_read_resources", {"part": "presets"})
        quant_presets = presets_res.get("items") or []
        if not quant_presets:
            raise RuntimeError("quant_read_resources(part='presets') returned 0 items")
        quant_verified = 0
        for preset in quant_presets:
            if preset.get("kind") != "strategy":
                continue
            preset_id = preset["id"]
            created_obj, _ = await session.call(
                "quant_create_object",
                {
                    "kind": "strategy",
                    "name": f"Sweep {preset_id}",
                    "preset": preset_id,
                    "data": {
                        "symbols": ["binance:BTCUSDT"],
                        "timeframe": "1d",
                        "start": expected["windowStart"],
                    },
                },
            )
            obj_id = created_obj["objectId"]
            try:
                code_chunks: list[str] = []
                code_cursor: str | None = None
                while True:
                    req_code: dict[str, Any] = {"objectId": obj_id, "part": "code"}
                    if code_cursor:
                        req_code["cursor"] = code_cursor
                    code_res, _ = await session.call("quant_read_object", req_code)
                    code_chunks.extend(f.get("text") or "" for f in (code_res.get("files") or []))
                    code_cursor = code_res.get("nextCursor")
                    if not code_cursor:
                        break
                code_text = "".join(code_chunks)
                if not code_text.strip():
                    raise RuntimeError(f"Quant strategy preset {preset_id} returned empty code")
                param_res, _ = await session.call(
                    "quant_validate_object", {"mode": "code", "objectId": obj_id, "code": code_text}
                )
                if param_res.get("errors") or param_res.get("valid") is False:
                    raise RuntimeError(f"Quant strategy preset {preset_id} code validation errors: {param_res!r}")
                quant_verified += 1
            finally:
                await session.call("quant_delete_object", {"objectId": obj_id})
        if quant_verified == 0:
            raise RuntimeError(f"No Quant strategy presets verified out of {len(quant_presets)} presets")

        # 3. Market official screener presets: dynamically enumerate OFFICIAL_PRESETS and run via MCP market_screen offline.
        market_presets = list(OFFICIAL_PRESETS)
        if not market_presets:
            raise RuntimeError("Market OFFICIAL_PRESETS is empty")

        market_presets_checked = 0
        market_preset_failures: list[dict[str, Any]] = []
        for preset in market_presets:
            preset_id = preset["id"]
            mode = preset.get("mode") or "formula"
            is_err, raw_text, body = await _raw_tool_call(
                session,
                "market_screen",
                {
                    "mode": mode,
                    "presetId": preset_id,
                    "asOf": expected["windowEnd"],
                    "fill": "none",
                },
            )
            if len(raw_text) > AI_ANSWER_LIMIT:
                market_preset_failures.append({"preset": preset_id, "error": f"oversized {len(raw_text)} chars"})
                continue
            if is_err:
                err_code = ((body or {}).get("error") or {}).get("code") if isinstance(body, dict) else None
                # Live-snapshot-only pools (limit-up / margin) may not exist historically asOf;
                # only internal crashes or invalid_input on an official preset are failures.
                if err_code not in {"unavailable", "not_found"}:
                    market_preset_failures.append({"preset": preset_id, "code": err_code, "sample": raw_text[:200]})
                    continue
            market_presets_checked += 1

        if market_preset_failures:
            raise RuntimeError(f"Market official screener preset failures: {market_preset_failures}")

        return {
            "ms": int((time.perf_counter() - started) * 1000),
            "chartBuiltinTotal": len(builtin_indicators),
            "chartBuiltinFinite": computed_with_values,
            "chartBuiltinAuxSkipped": len(expected_aux_errors),
            "quantPresetsTotal": len(quant_presets),
            "quantStrategiesVerified": quant_verified,
            "marketPresetsTotal": len(market_presets),
            "marketPresetsChecked": market_presets_checked,
        }
    finally:
        await session.close()
