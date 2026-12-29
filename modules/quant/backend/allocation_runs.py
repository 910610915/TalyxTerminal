"""Allocation run execution, 2D sweep (zero @costMultiple, keeps weights_move), lookahead check, and snapshot publication.

Built on Wave 1's unified ``RunStore``, ``DataFreezeStore``, and 3-table immutable ``LibraryStore``.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from talyx_sdk import ContractError
from talyx_sdk.atomic import write_json_atomic
from talyx_sdk.i18n import t

from vocabulary.trading_day import trading_day

from ..native import allocation_run as AR
from ..native import allocation_work as W
from ..native.allocation_calendar import close_stamps, primary_dates
from ..native.allocation_holdings import is_perpetual_instrument
from ..native.allocation_limits import method_fields
from ..native.allocation_prices import align_auxiliary
from ..native.allocation_shock import shock_row
from ..native.market_facts import column_aliases, instant_ms
from . import allocation_prep as P
from . import allocation_sweep as S
from .code_universe import membership
from .data_freeze import normalize_symbol_list, universe_request
from .object_params import check_values, project_parameters
from .public_runs import build_run_summary_card
from .research_calendar import require_clocks
from .run_flow import COMPLETED
from .run_store import compact_progress, resolve_until_intent

GROUP_CAP = "group_max:"


def group_caps(params: dict[str, Any], changes: dict[str, Any]) -> dict[str, Any]:
    """Translate ``group_max:<group>`` sweep axes into ``group_limits`` rows (no ``count`` column)."""
    plain = {name: value for name, value in changes.items() if not name.startswith(GROUP_CAP)}
    caps = {name[len(GROUP_CAP):]: value for name, value in changes.items() if name.startswith(GROUP_CAP)}
    if not caps:
        return plain
    limits = [dict(row) for row in params.get("group_limits") or []]
    for group, value in caps.items():
        row = next((r for r in limits if r.get("group") == group), None)
        if row is None:
            limits.append({"group": group, "min": "", "max": str(value)})
        else:
            row["max"] = str(value)
    return {**plain, "group_limits": limits}


def expand_axis_values(axis: dict[str, Any]) -> list[Any]:
    if axis.get("values") is not None:
        return list(axis["values"])
    start = axis.get("start")
    stop = axis.get("stop")
    step = axis.get("step")
    if start is None or stop is None or not step:
        raise ContractError("invalid_input", t("Sweep axis '{name}' requires values or start/stop/step.", name=axis.get("name", "")))
    vals: list[float] = []
    cur = float(start)
    st = float(step)
    end = float(stop)
    if st <= 0:
        raise ContractError("invalid_input", t("Sweep axis step must be positive."))
    while cur <= end + 1e-12 and len(vals) <= 1000:
        vals.append(int(cur) if float(cur).is_integer() and float(st).is_integer() else round(cur, 8))
        cur += st
    return vals


def _is_strategy_row(row: dict[str, Any]) -> bool:
    return bool(row.get("versionId") or row.get("strategyObjectId"))


def _extract_workspace_strategy_returns(
    strat_obj: dict[str, Any],
    strat_run: dict[str, Any],
    services,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Extract verified daily returns and metadata from a completed workspace Strategy single run."""
    run_dir = services.run_store.run_dir(strat_run["id"])
    daily_path = run_dir / "tables" / "daily.parquet"
    if not daily_path.is_file():
        raise ContractError(
            "no_data",
            t("Strategy '{name}' run has no daily returns table.", name=strat_obj["name"]),
        )
    daily_df = pd.read_parquet(daily_path)
    if daily_df.empty:
        raise ContractError(
            "no_data",
            t("Strategy '{name}' run has empty daily returns.", name=strat_obj["name"]),
        )
    report_path = run_dir / "report.json"
    report_doc = json.loads(report_path.read_text(encoding="utf-8")) if report_path.is_file() else {}
    work = report_doc.get("work") or {}
    insts = work.get("instruments") or ((strat_run.get("symbols") or {}).get("instruments") or [])
    currencies = [
        inst.get("currency") or inst.get("quote")
        for inst in insts
        if inst.get("currency") or inst.get("quote")
    ]
    calendars = [inst.get("calendarId") for inst in insts if inst.get("calendarId")]
    eff_run = (strat_run.get("effectiveSettings") or strat_run.get("settings") or {}).get("run") or {}
    currency = str(work.get("currency") or eff_run.get("currency") or (currencies[0] if currencies else "USD"))
    calendar_id = str(calendars[0] if len(set(calendars)) == 1 else (calendars[0] if calendars else "XNYS"))

    if "closeTime" not in daily_df or daily_df["closeTime"].isna().any():
        raise ContractError(
            "unavailable",
            t("Strategy '{name}' run lacks verified bar close timestamps.", name=strat_obj["name"]),
        )
    available = daily_df["availableAt"] if "availableAt" in daily_df else daily_df["closeTime"]
    if available.isna().any() or (available < daily_df["closeTime"]).any():
        raise ContractError(
            "unavailable",
            t("Strategy '{name}' run lacks verified availability timestamps.", name=strat_obj["name"]),
        )
    avail_series = pd.to_datetime(available, unit="ms", utc=True)
    ret_col = "return" if "return" in daily_df.columns else "value"
    out_df = pd.DataFrame({
        "date": daily_df["date"].astype("string"),
        "value": pd.to_numeric(daily_df[ret_col], errors="coerce").astype("float64"),
        "availableAt": avail_series,
    })
    meta = {
        "strategyObjectId": strat_obj["id"],
        "resolvedRunId": strat_run["id"],
        "name": strat_obj["name"],
        "currency": currency,
        "calendarId": calendar_id,
        "netOfCost": True,
    }
    return out_df, meta


def _freeze_workspace_strategies(
    record: dict[str, Any],
    services,
    pool_rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Resolve ``strategyObjectId`` pool entries to latest completed single runs and freeze their returns inside ``run_dir``."""
    ws_rows = [r for r in pool_rows if isinstance(r, dict) and r.get("strategyObjectId") and not r.get("versionId")]
    if not ws_rows:
        return []
    run_dir = services.run_store.run_dir(record["id"])
    dest_dir = run_dir / "strategy_returns"
    manifest_path = dest_dir / "manifest.json"
    existing_manifest: dict[str, Any] = {}
    if manifest_path.is_file():
        existing_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    dest_dir.mkdir(parents=True, exist_ok=True)
    refs: list[dict[str, Any]] = []
    manifest: dict[str, Any] = dict(existing_manifest)
    ws_id = record["workspaceId"]

    for row in ws_rows:
        soid = str(row["strategyObjectId"])
        parquet_path = dest_dir / f"{soid}.parquet"
        # Preserve already-frozen returns when re-running from an existing run (`ofRunId`).
        if soid in existing_manifest and parquet_path.is_file():
            meta = existing_manifest[soid]
            refs.append({
                "strategyObjectId": soid,
                "resolvedRunId": meta["resolvedRunId"],
                "name": meta["name"],
            })
            continue
        strat_obj = services.store.get(soid)
        if strat_obj["kind"] != "strategy" or strat_obj["workspaceId"] != ws_id:
            raise ContractError(
                "conflict",
                t("Referenced strategy '{object_id}' does not belong to this workspace.", object_id=soid),
            )
        runs = services.run_store.list_for_object(
            soid, workspace_id=ws_id, run_kind="single", state=COMPLETED
        )
        if not runs:
            raise ContractError(
                "conflict",
                t(
                    "Strategy '{name}' has no completed single run yet. Run it first before using it in Allocation.",
                    name=strat_obj["name"],
                ),
            )
        latest_run = runs[0]
        frame, meta = _extract_workspace_strategy_returns(strat_obj, latest_run, services)
        frame.to_parquet(parquet_path, index=False)
        manifest[soid] = meta
        refs.append({
            "strategyObjectId": soid,
            "resolvedRunId": latest_run["id"],
            "name": strat_obj["name"],
        })

    write_json_atomic(manifest_path, manifest)
    services.run_store.update(record["id"], workspaceStrategyRefs=refs)
    return refs


def _load_strategy_snapshots(
    services,
    pool_rows: list[dict[str, Any]],
    *,
    strategy_returns_dir: Path | None = None,
):
    """Load immutable ``strategy_returns`` snapshots (``versionId``) and frozen workspace strategy returns (``strategyObjectId``)."""
    strat_returns: dict[str, pd.Series] = {}
    strat_known = {}
    strat_calendars: dict[str, str] = {}
    enriched_pool: list[dict[str, Any]] = []

    ws_manifest: dict[str, Any] = {}
    if strategy_returns_dir is not None and (strategy_returns_dir / "manifest.json").is_file():
        ws_manifest = json.loads((strategy_returns_dir / "manifest.json").read_text(encoding="utf-8"))

    for row in pool_rows:
        r = dict(row)
        vid = r.get("versionId")
        soid = r.get("strategyObjectId") if not vid else None
        if vid:
            item, ver = services.library.store.require_kind(str(vid), {"strategy_returns"})
            frame = services.library.store.read_values_frame(str(vid))
            if frame.empty:
                raise ContractError("no_data", t("Strategy snapshot version {version_id} has no return rows.", version_id=vid))
            if ver["meta"]["unit"] != "return" or ("field" in frame and not frame["field"].eq("return").all()):
                raise ContractError("invalid_input", t("Expected daily strategy returns."))
            date_col = "date" if "date" in frame.columns else "datetime"
            dts = pd.to_datetime(frame[date_col], utc=True).dt.tz_localize(None).dt.normalize()
            vals = pd.to_numeric(frame["value"], errors="coerce").to_numpy(dtype=np.float64)
            if dts.duplicated().any() or not np.isfinite(vals).all():
                raise ContractError("invalid_input", t("Expected one finite strategy return per trading day."))
            series = pd.Series(vals, index=dts)
            ticker = str(vid)
            if ticker in strat_returns:
                raise ContractError("invalid_input", t("Each strategy in the pool needs a unique identifier."))
            r["ticker"] = ticker
            r.setdefault("group", "Strategies")
            r.update({k: ver[k] for k in ("currency", "calendarId", "netOfCost", "version")})
            r["name"] = item["name"]
            availability = pd.to_datetime(frame["availableAt"], utc=True)
            if availability.isna().any():
                raise ContractError("invalid_input", t("Every strategy return needs an availability time."))
            strat_known[ticker] = pd.Series(pd.DatetimeIndex(availability).as_unit("ms").asi8, index=dts)
            strat_returns[ticker] = series
            strat_calendars[ticker] = ver["calendarId"]
        elif soid:
            soid_s = str(soid)
            if strategy_returns_dir is None or soid_s not in ws_manifest:
                raise ContractError(
                    "conflict",
                    t("Frozen returns for workspace strategy '{object_id}' are missing; re-run the allocation.", object_id=soid_s),
                )
            parquet_path = strategy_returns_dir / f"{soid_s}.parquet"
            if not parquet_path.is_file():
                raise ContractError(
                    "not_found",
                    t("Frozen returns table for workspace strategy '{object_id}' is missing.", object_id=soid_s),
                )
            meta = ws_manifest[soid_s]
            frame = pd.read_parquet(parquet_path)
            dts = pd.to_datetime(frame["date"], utc=True).dt.tz_localize(None).dt.normalize()
            vals = pd.to_numeric(frame["value"], errors="coerce").to_numpy(dtype=np.float64)
            if dts.duplicated().any() or not np.isfinite(vals).all():
                raise ContractError("invalid_input", t("Expected one finite strategy return per trading day."))
            series = pd.Series(vals, index=dts)
            ticker = soid_s
            if ticker in strat_returns:
                raise ContractError("invalid_input", t("Each strategy in the pool needs a unique identifier."))
            r["ticker"] = ticker
            r["strategyObjectId"] = soid_s
            r["resolvedRunId"] = meta["resolvedRunId"]
            r.setdefault("group", "Strategies")
            r["currency"] = meta["currency"]
            r["calendarId"] = meta["calendarId"]
            r["netOfCost"] = bool(meta.get("netOfCost", True))
            r["name"] = meta["name"]
            availability = pd.to_datetime(frame["availableAt"], utc=True)
            if availability.isna().any():
                raise ContractError("invalid_input", t("Every strategy return needs an availability time."))
            strat_known[ticker] = pd.Series(pd.DatetimeIndex(availability).as_unit("ms").asi8, index=dts)
            strat_returns[ticker] = series
            strat_calendars[ticker] = meta["calendarId"]
        enriched_pool.append(r)
    return strat_returns, strat_calendars, enriched_pool, strat_known


def _synthesize_cross_fx(bars: pd.DataFrame, code: str, base: str) -> tuple[pd.DataFrame, str | None]:
    """Synthesize cross FX column ``FX:<code>_<base>`` from USD legs when both ``FX:<code>_USD`` and ``FX:<base>_USD`` exist."""
    if bars is None or bars.empty:
        return bars, None
    cols = set(bars["column"].astype(str).unique().tolist())
    direct_pair = f"FX:{code}_{base}"
    if direct_pair in cols:
        return bars, direct_pair
    leg_c = next((c for c in (f"FX:{code}_USD", f"{code}USD=X", f"{code}USD", f"{code}/USD") if c in cols), None)
    leg_b = next((c for c in (f"FX:{base}_USD", f"{base}USD=X", f"{base}USD", f"{base}/USD") if c in cols), None)
    if not leg_c or not leg_b:
        return bars, None
    sub = bars[bars["column"].astype(str).isin({leg_c, leg_b})].sort_values("label")
    piv = sub.pivot_table(index="label", columns="column", values="close", aggfunc="last").sort_index().ffill()
    if leg_c not in piv.columns or leg_b not in piv.columns:
        return bars, None
    ratio = (piv[leg_c].astype(float) / piv[leg_b].astype(float)).replace([np.inf, -np.inf], np.nan).dropna()
    if ratio.empty:
        return bars, None
    cross_df = pd.DataFrame({"label": ratio.index.astype("int64"), "column": direct_pair, "close": ratio.to_numpy(dtype=np.float64)})
    cross_df["sessionDate"] = pd.to_datetime(cross_df["label"], unit="ms").dt.date.astype(str)
    return pd.concat([bars, cross_df], ignore_index=True), direct_pair


def _parse_delisted_dates(info):
    out = {}
    for inst in info["instruments"]:
        stamp = instant_ms(inst.get("delistedAt") or inst.get("retiredAt"))
        if stamp is not None:
            day = trading_day(stamp, inst["timezone"], inst.get("dayStart"), unit="ms")
            out[inst["column"]] = pd.Timestamp(day)
    return out


def _read_allocation_material(store, fid, strategy_returns=None, strategy_calendars=None):
    """Only the manifest determines which market and auxiliary partitions are read."""
    with store.lease(fid):
        bars, info = store.read_bars(fid)
        calendars = {i["column"]: i["calendarId"] for i in info["instruments"]}
        calendars.update(strategy_calendars or {})
        clocks = require_clocks(info, bars, calendars.values())
        days = pd.DatetimeIndex([]) if bars.empty else pd.DatetimeIndex(bars["sessionDate"].unique())
        for name, series in (strategy_returns or {}).items():
            sessions = clocks[calendars[name]]["sessions"]
            invalid = set(series.index.strftime("%Y-%m-%d")) - sessions.keys()
            if invalid:
                raise ContractError("conflict", t("There is no verified trading session on {day}.", day=min(invalid)))
            days = days.union(series.index)
        decisions = close_stamps(primary_dates(days.sort_values(), calendars, clocks), calendars, clocks)
        frames = [bars]
        for kind in ("fx", "benchmark", "riskFree"):
            extra = store.read_extra(fid, kind)
            if not extra:
                continue
            if kind == "riskFree":
                info["rates"] = extra["byInstrument"]["^IRX"]["rows"]
                continue
            for symbol, item in extra["byInstrument"].items():
                if not item["rows"]:
                    continue
                part = pd.DataFrame(item["rows"])
                if kind == "fx":
                    part["column"] = symbol
                    if item["invert"]:
                        part["close"] = 1.0 / part["close"]
                else:
                    part["column"] = "benchmark:" + item["instrument"]["instrumentId"]
                    info.setdefault("benchmarks", {})[symbol] = {
                        "column": part["column"].iat[0],
                        "currency": P.money(item["instrument"].get("currency") or item["instrument"].get("quote")),
                    }
                frames.append(align_auxiliary(decisions, part))
        funding_extra = store.read_extra(fid, "funding")
        if funding_extra and isinstance(funding_extra, dict):
            info["funding"] = funding_extra.get("byInstrument") or {}
    return pd.concat(frames, ignore_index=True), info


def _match_symbol_column(sym, bars, info):
    columns = list(bars["column"].unique())
    aliases = column_aliases(info["instruments"], columns)
    return columns[aliases[sym]] if sym in aliases else None


def _reconcile_pool_rows_with_bars(pool_rows, bars, info):
    """Map exact ids before human aliases. A collision never removes a different instrument."""
    instruments = info["instruments"]
    by_column = {i["column"]: i for i in instruments}
    aliases = column_aliases(instruments, list(by_column))
    snapshot_names = {row["ticker"] for row in pool_rows if _is_strategy_row(row)}
    out, seen = [], set()
    if not any(not _is_strategy_row(row) for row in pool_rows):
        pool_rows = [*({"instrumentId": i["instrumentId"]} for i in instruments), *pool_rows]
    for row in pool_rows:
        if _is_strategy_row(row):
            out.append(row)
            continue
        name = row.get("instrumentId") or row["ticker"]
        if name not in aliases:
            raise ContractError("not_found", t("The freeze has no unique column for {symbol}.", symbol=name))
        inst = instruments[aliases[name]]
        iid, ticker = inst["instrumentId"], inst["column"]
        if iid in seen:
            continue
        if ticker in snapshot_names:
            raise ContractError("ambiguous", t("The pool contains multiple columns named {symbol}.", symbol=ticker))
        seen.add(iid)
        group = row.get("group")
        if not group:
            group = P.GROUP_BY_CLASS.get(inst.get("assetClass"), group or "Other")
        out.append({
            **row,
            "ticker": ticker,
            "instrumentId": iid,
            "group": group,
            "name": row.get("name") or inst.get("name") or ticker,
            "currency": inst.get("currency") or inst.get("quote") or row.get("currency"),
            **({"marketType": inst["marketType"]} if inst.get("marketType") else {}),
            **({"assetClass": inst["assetClass"]} if inst.get("assetClass") else {}),
        })
    return out


def _pool_has_perpetual(pool_rows, raw_symbols, normalized_symbols, list_members=None) -> bool:
    for row in pool_rows or ():
        if isinstance(row, dict) and not _is_strategy_row(row):
            sym = str(row.get("ticker") or row.get("symbol") or row.get("instrumentId") or "")
            if is_perpetual_instrument(sym, row):
                return True
    for item in raw_symbols or ():
        if isinstance(item, dict):
            inst = item.get("instrument") if isinstance(item.get("instrument"), dict) else item
            sym = str(inst.get("displaySymbol") or inst.get("symbol") or inst.get("instrumentId") or "")
            if is_perpetual_instrument(sym, inst):
                return True
        elif isinstance(item, str) and is_perpetual_instrument(item):
            return True
    for sym in normalized_symbols or ():
        if isinstance(sym, str) and is_perpetual_instrument(sym):
            return True
    for item in list_members or ():
        if isinstance(item, dict):
            inst = item.get("instrument") if isinstance(item.get("instrument"), dict) else item
            sym = str(inst.get("displaySymbol") or inst.get("symbol") or inst.get("instrumentId") or "")
            if is_perpetual_instrument(sym, inst):
                return True
        elif isinstance(item, str) and is_perpetual_instrument(item):
            return True
    return False


async def _freeze_for_allocation(
    services, settings, pool_rows, call, *,
    strategy_returns=None, sweep_rates=False,
    resolved_source: str | None = None, depth_conflict_resolution: str | None = None,
    cache_only: bool = False,
):
    from .run_data_plan import build_run_data_plan

    data, params = settings.get("data") or {}, settings.get("params") or {}
    plan = build_run_data_plan(
        data_cfg=data, run_cfg=settings.get("run") or {}, object_kind="allocation",
        resolved_source=resolved_source, depth_conflict_resolution=depth_conflict_resolution,
        cache_only=bool(cache_only or data.get("cacheOnly")),
    )
    base = P.money(params.get("currency") or "USD")
    benchmark = P.resolved_benchmark(params)
    allocation = {"base": base, "currencies": sorted({P.money(r.get("currency") or r.get("quote")) for r in pool_rows}),
                  "benchmark": [symbol for symbol, _ in benchmark["parts"]],
                  "irx": sweep_rates or params.get("risk_free") == "tbill",
                  "includeFunding": bool(params.get("include_funding", True))}
    selection = universe_request(data)
    list_id = selection["list_id"]
    index = selection["index"]
    symbols = normalize_symbol_list([*(selection["symbols"] or []),
                                     *(r for r in pool_rows if not _is_strategy_row(r))])
    freeze_id = settings.get("freezeId") or data.get("freezeId")
    if not freeze_id:
        if symbols and list_id:
            symbols = normalize_symbol_list([*services.lists.read(list_id)["members"], *symbols])
            list_id = None
        _, end = resolve_until_intent(data)
        start = data.get("start") or data.get("since")
        if strategy_returns:
            first = min(s.index.min() for s in strategy_returns.values()).date().isoformat()
            last = max(s.index.max() for s in strategy_returns.values()).date().isoformat()
            allocation.update(strategyStart=first, strategyEnd=last,
                              strategyCalendars=sorted({r["calendarId"] for r in pool_rows if _is_strategy_row(r) and r.get("calendarId")}))
        if not symbols and not list_id and not index:
            if not strategy_returns:
                raise ContractError("invalid_input", t("Expected daily strategy returns."))
            freeze_id = await services.freeze.allocation_auxiliaries(
                first, last, allocation, call=call, cache_only=plan.cache_only,
            )
        else:
            req_extras = list(data.get("extras") or [])
            if selection["by_code"]:
                for extra_name in ("shares", "st", "fx"):
                    if extra_name not in req_extras:
                        req_extras.append(extra_name)
            include_funding = bool(params.get("include_funding", True))
            if include_funding and "funding" not in req_extras:
                list_members = services.lists.read(list_id)["members"] if list_id else None
                if _pool_has_perpetual(pool_rows, data.get("symbols"), symbols, list_members):
                    req_extras.append("funding")
            result = await services.freeze.freeze_bars(
                symbols=symbols or None, list_id=list_id, index=index, timeframe=data.get("timeframe", "1d"),
                start=start or "2020-01-01", end=end, extras=req_extras or None,
                allocation=allocation, export=False, call=call, by_code=selection["by_code"],
                source=plan.source, replace_source=plan.replace_source, cache_only=plan.cache_only)
            freeze_id = result["freezeId"]
    return freeze_id


async def _allocation_data(services, freeze_id, strategy_returns=None, strategy_calendars=None):
    if not freeze_id:
        raise ContractError("unavailable", t("This historical freeze lacks the metadata required to rerun."))
    bars, info = await asyncio.to_thread(_read_allocation_material, services.freeze_store, freeze_id,
                                         strategy_returns, strategy_calendars)
    calendars = {i["column"]: i["calendarId"] for i in info["instruments"]}
    zones = {i["column"]: i["timezone"] for i in info["instruments"]}
    return bars, info, calendars, zones, _parse_delisted_dates(info)


def _benchmark_currency(part: dict[str, Any] | None, col: str, info: dict[str, Any]) -> str:
    if part:
        part_inst = part.get("instrument") if isinstance(part.get("instrument"), dict) else {}
        raw = part.get("currency") or part.get("quote") or part_inst.get("currency") or part_inst.get("quote")
        return P.money(raw)
    inst = next((i for i in info.get("instruments") or [] if i.get("column") == col), None)
    return P.money(inst.get("currency") or inst.get("quote")) if inst else ""


def _wire_fx_and_benchmark(obj, params, pool_rows, bars, info):
    params = dict(params)
    for field in ("benchmarkColumns", "benchmarkLabel", "benchmarkUnavailable", "fxColumns"):
        params.pop(field, None)
    selected = P.resolved_benchmark(params)
    target = P.money(params.get("currency") or "USD")
    currencies = {row["ticker"]: P.money(row.get("currency") or row.get("quote")) for row in pool_rows}
    weights = {}
    for symbol, weight in selected["parts"]:
        part = info.get("benchmarks", {}).get(symbol)
        col = part["column"] if part else _match_symbol_column(symbol, bars, info) if not bars.empty else None
        if col is None:
            if W.needs_benchmark(params):
                raise ContractError("no_data", t("Benchmark symbol {symbol} has no bars in the selected period.", symbol=symbol))
            params["benchmarkUnavailable"] = symbol
            break
        weights[col] = float(weight)
        bench_ccy = _benchmark_currency(part, col, info)
        if part or (bench_ccy and not currencies.get(col)):
            currencies[col] = bench_ccy
    if weights and "benchmarkUnavailable" not in params:
        params.update(benchmarkColumns=weights, benchmarkLabel=selected["label"])
    fx = {}
    for name, code in currencies.items():
        if not code or code == target:
            continue
        if target == "USD" or code == "USD":
            fx[name] = {"column": f"FX:{target if code == 'USD' else code}_USD", "invert": code == "USD"}
        else:
            bars, column = _synthesize_cross_fx(bars, code, target)
            if column is None:
                raise ContractError("no_data", t("Missing FX rate for {code} to {target}.", code=code, target=target))
            fx[name] = {"column": column, "invert": False}
    if fx:
        params["fxColumns"] = fx
    return bars, params


def _risk_free_spec(params, info):
    if params.get("risk_free") == "tbill":
        if not info.get("rates"):
            raise ContractError("no_data", t("The freeze has no Treasury bill rates."))
        return {"basis": "irx", "rows": [[row["knownAt"], row["close"]] for row in info["rates"]]}
    if params.get("risk_free") == "fixed":
        return {"basis": "fixed", "pct": float(params.get("risk_free_pct", 4.0))}
    return {"basis": "zero"}


def allocation_pool(settings):
    params = settings.get("params") or {}
    return P.pool_of({"settings": settings}, params) or [dict(r) for r in params.get("pool") or [] if isinstance(r, dict)]


def sweep_axes(axes, settings, pool, directory=None, entry=None):
    if not 1 <= len(axes) <= 2:
        raise ContractError("invalid_input", t("Allocation sweep accepts 1 or 2 parameter axes."))
    params = settings["params"]
    if settings["mode"] == "code":
        definitions, errors = project_parameters(directory, entry)
        if errors:
            raise ContractError("invalid_input", errors[0]["message"])
        allowed = {"lookback", "frequency", "align"} | {
            d["name"] for d in definitions if d["type"] in {"choice", "int", "float", "bool"}}
    else:
        allowed = method_fields(params.get("objective", "min_risk")) - {
            "capital", "pool", "currency", "benchmark", "costs", "budget", "include_funding",
        }
        if "group_limits" in allowed:
            allowed.remove("group_limits")
            allowed.update(GROUP_CAP + row["group"] for row in pool if row.get("group"))
        if params.get("covariance") != "ew":
            allowed.discard("ew_half_life")
        if params.get("risk_free") != "fixed":
            allowed.discard("risk_free_pct")
        if not params.get("short_cap"):
            allowed.discard("borrow_pct")
        long_cap_s = float(params["long_cap"]) if params.get("long_cap") not in (None, "") else 100.0
        net_s = float(params["net"]) if params.get("net") not in (None, "") else 100.0
        if not (long_cap_s > 100.0 or net_s > 100.0):
            allowed.discard("margin_interest_pct")
        if not params.get("risk_cap"):
            allowed.discard("risk_cap_measure")
        if not ({params.get("risk_measure"), params.get("risk_cap_measure") if params.get("risk_cap") else None} & {"cvar", "cdar"}):
            allowed.discard("confidence")
        if params.get("objective", "min_risk") == "min_risk" and not params.get("min_return"):
            allowed.discard("expected_returns")
    names = [ax["name"] for ax in axes]
    if len(set(names)) != len(names) or not set(names) <= allowed:
        raise ContractError("invalid_input", t("Choose distinct parameters supported by this allocation method."))
    values = [expand_axis_values(ax) for ax in axes]
    if math.prod(map(len, values)) > 1000:
        raise ContractError("invalid_input", t("Sweep exceeds maximum 1,000 grid combinations."))
    for row in values:
        if len(row) < 2 or len(set(row)) != len(row):
            raise ContractError("invalid_input", t("Each sweep axis needs at least two distinct values."))
        if all(type(x) in (int, float) and math.isfinite(x) for x in row) or all(isinstance(x, str) for x in row):
            row.sort()
        else:
            raise ContractError("invalid_input", t("Use consistent, finite sweep values."))
    return names, values


async def prepare_allocation(record, args, services, call):
    settings = {**record["settings"], "data": record["dataRequest"]}
    axes = args.get("axes") or []
    pool = allocation_pool(settings)
    if record["runKind"] == "sweep":
        sweep_axes(axes, settings, pool, services.run_store.run_dir(record["id"]) / "source", record["entry"])
    await asyncio.to_thread(_freeze_workspace_strategies, record, services, pool)
    strat_dir = services.run_store.run_dir(record["id"]) / "strategy_returns"
    returns, _, pool, _ = await asyncio.to_thread(
        _load_strategy_snapshots, services, pool, strategy_returns_dir=strat_dir if strat_dir.is_dir() else None
    )
    args_dict = args if isinstance(args, dict) else {}
    return await _freeze_for_allocation(
        services, settings, pool, call, strategy_returns=returns,
        sweep_rates=any(a["name"] == "risk_free" and "tbill" in expand_axis_values(a) for a in axes),
        resolved_source=args_dict.get("resolvedSource") or args_dict.get("source"),
        depth_conflict_resolution=args_dict.get("depthConflictResolution"),
        cache_only=bool(args_dict.get("cacheOnly") or (settings.get("data") or {}).get("cacheOnly")),
    )


async def compute_allocation(record, args, services, *, check=False):
    settings = record["settings"]
    code = settings["mode"] == "code"
    data = record["dataRequest"]
    pool = allocation_pool({**settings, "data": data})
    run_id = record["id"]
    run_dir = services.run_store.run_dir(run_id)
    strat_dir = (services.root / "strategy_returns") if (services.root / "strategy_returns").is_dir() else (
        run_dir / "strategy_returns" if (run_dir / "strategy_returns").is_dir() else None
    )
    strat_returns, strat_calendars, pool_rows, strat_known = _load_strategy_snapshots(
        services, pool, strategy_returns_dir=strat_dir
    )
    bars, info, mkt_calendars, zones, delisted_dates = await _allocation_data(
        services, record["freezeId"], strat_returns, strat_calendars)
    pool_rows = _reconcile_pool_rows_with_bars(pool_rows, bars, info)
    params = {**settings["params"], "pool": pool_rows}
    bars, base_params = _wire_fx_and_benchmark(record, params, pool_rows, bars, info)
    source = services.entry(record) if code else None
    if code and not source:
        raise ContractError("invalid_input", t("The allocation code is missing."))
    definitions = []
    if code:
        definitions, errors = project_parameters(services.source, record["entry"])
        if errors:
            raise ContractError("invalid_input", errors[0]["message"])
    names = {i["column"]: i["instrumentId"] for i in info["instruments"]}

    def selected(times):
        mask = membership(services.root, times, list(names.values()))
        return dict(zip(names, mask.T, strict=True))

    funding_events = None
    if "funding" in info and isinstance(info.get("funding"), dict):
        raw_funding = info["funding"]
        funding_events = {}
        for inst in info.get("instruments") or ():
            col = inst.get("column")
            iid = inst.get("instrumentId")
            rows = raw_funding.get(iid) or raw_funding.get(col) or raw_funding.get(inst.get("symbol"))
            if col and rows:
                funding_events[col] = list(rows)

    material = dict(bars=bars, zones=zones, calendars={**mkt_calendars, **strat_calendars},
                    strategy_returns=strat_returns, strategy_known=strat_known, roots=(services.source, services.common),
                    sessions=info["calendars"], code_source=source, delisted_dates=delisted_dates,
                    membership=selected if (services.root / "membership.npz").is_file() else None,
                    since=data.get("start") or data.get("since"), until=record["resolvedUntil"],
                    funding_events=funding_events, instruments=info.get("instruments"))

    def execute(changes, target):
        editable = {**params, **group_caps(params, changes)}
        if definitions:
            declared = {d["name"]: editable.get(d["name"], d["default"]) for d in definitions}
            check_values(definitions, declared)
            editable.update(declared)
        effective = P.validate_allocation_settings(editable, code=code, expand=True)
        effective.update({k: base_params[k] for k in P.DERIVED if k in base_params})
        rf = _risk_free_spec(effective, info)
        result = AR.execute_allocation_run(**material, settings=effective, output_dir=target,
                                           risk_free_spec=rf, check=check)
        if not check and not result["periods"]:
            raise ContractError("no_data", t("No eligible assets in any rebalance window."))
        return result, rf, effective

    def report(out, rf_spec, eff_params):
        return {"metrics": out["metrics"], "sections": out["sections"], "symbols": out["symbols"],
                "warnings": out["warnings"], "currentWeights": out["currentWeights"], "scenarios": [],
                "riskFreeSpec": rf_spec, "effectiveSettings": {**settings, "params": eff_params}}

    if record["runKind"] == "single" or check:
        out, rf_spec, eff_params = await asyncio.to_thread(execute, {}, run_dir)
        return out if check else report(out, rf_spec, eff_params)

    axis_names, axis_vals = sweep_axes(args["axes"], settings, pool_rows, services.source, record["entry"])
    combos = list(itertools.product(*axis_vals))
    cells_rows: list[dict[str, Any]] = []
    cell_weights_by_pos: dict[tuple[int, int], dict[str, dict[str, float]]] = {}
    n_cols_grid = len(axis_vals[1]) if len(axis_vals) == 2 else 1

    for idx, combo in enumerate(combos):
        r_idx = idx // n_cols_grid
        c_idx = idx % n_cols_grid
        changes = dict(zip(axis_names, combo, strict=True))
        saved = {"param." + k if k in {"cell", "row", "col", "state", "error", "cagr", "sharpe", "vol",
                                        "maxDrawdown", "turnover", "weightsMove"} else k: v for k, v in changes.items()}
        try:
            target = run_dir / "cells" / str(idx)
            out, rf_spec, eff_params = await asyncio.to_thread(execute, changes, target)
            write_json_atomic(target / "report.json", report(out, rf_spec, eff_params))
            m = out["metrics"]
            cell_weights_by_pos[(r_idx, c_idx)] = {
                str(p["heldFrom"].date()): {k: float(v) for k, v in p["weights"].items()}
                for p in out["periods"]
            }
            cells_rows.append({
                "cell": idx,
                "row": r_idx,
                "col": c_idx,
                "state": "completed",
                **saved,
                "cagr": m.get("cagr"),
                "sharpe": m.get("sharpe"),
                "vol": m.get("vol"),
                "maxDrawdown": m.get("maxDrawdown"),
                "turnover": m.get("turnover"),
            })
        except (ContractError, ValueError, ArithmeticError, RuntimeError, TypeError, KeyError, ImportError, NameError) as error:
            cells_rows.append({"cell": idx, "row": r_idx, "col": c_idx, "state": "failed", **saved, "error": str(error)})
        services.progress(compact_progress({"runId": run_id, "number": record["number"], "stage": "sweep", "done": idx + 1, "total": len(combos), "progress": (idx + 1) / len(combos)}))

    moves = S.weights_move(cell_weights_by_pos)
    for row in cells_rows:
        row["weightsMove"] = moves.get((row["row"], row["col"]))

    tables_dir = run_dir / "tables"
    tables_dir.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(cells_rows).to_parquet(tables_dir / "cells.parquet", index=False)

    completed_cells = [r for r in cells_rows if r["state"] == "completed"]
    ranked = [r for r in completed_cells if r["sharpe"] is not None]
    best = max(ranked, key=lambda r: float(r["sharpe"])) if ranked else None
    headline = {
        "cells": len(cells_rows),
        "completed": len(completed_cells),
        "failed": len(cells_rows) - len(completed_cells),
        "undefinedSharpe": len(completed_cells) - len(ranked),
        "bestSharpe": best["sharpe"] if best else None,
        "bestCagr": best["cagr"] if best else None,
        "bestCell": best["cell"] if best else None,
    }
    if not cell_weights_by_pos:
        raise ContractError("execution_failed", t("No sweep cell completed successfully.") + " " + cells_rows[0]["error"])
    return {"metrics": headline, "sections": {"sweep": {"axes": axis_names, "cells": cells_rows}},
            "effectiveSettings": {**settings, "params": base_params}}


async def analyze_allocation_lookahead(run: dict[str, Any], services, call) -> dict[str, Any]:
    """On-demand truncation lookahead check for Allocation `code` mode."""
    settings = run.get("settings") or {}
    if settings.get("mode") != "code":
        raise ContractError("invalid_input", t("Lookahead check applies to Allocation code mode runs only."))

    badge = await compute_allocation(run, {}, services, check=True)
    return {
        "runId": run["id"],
        "kind": "lookahead",
        "data": badge,
        "summary": build_run_summary_card(run, run.get("metrics") or {}),
    }


def compute_shock_preview(run: dict[str, Any], services, target: str, shock_pct: float) -> dict[str, Any]:
    """Millisecond pure-memory covariance shock preview using stored `shock-basis.json`."""
    basis_path = Path(run["directory"]) / "shock-basis.json"
    if not basis_path.is_file():
        raise ContractError("not_found", t("Shock basis data for this run is missing."))
    basis = json.loads(basis_path.read_text(encoding="utf-8"))
    try:
        row = shock_row(basis["names"], basis["weights"], basis["cov"], basis["groups"], target, shock_pct)
    except ValueError as error:
        raise ContractError("invalid_input", str(error)) from error
    if row is None:
        raise ContractError("invalid_input", t("Shock target '{target}' is not in this allocation pool.", target=target))
    return {"target": target, "shockPct": shock_pct, **row}


def compute_cost_sensitivity(run: dict[str, Any], services, multiples: list[float] | None = None) -> list[dict[str, Any]]:
    """Millisecond pure-memory post-hoc cost sensitivity from stored `tables/daily.parquet`."""
    mults = multiples or [0.0, 0.5, 1.0, 2.0, 3.0]
    if any(not math.isfinite(value) or value < 0 for value in mults):
        raise ContractError("invalid_input", t("Use nonnegative, finite cost multiples."))
    daily_path = Path(run["directory"]) / "tables" / "daily.parquet"
    if not daily_path.is_file():
        raise ContractError("not_found", t("Allocation daily table for this run is missing."))
    df = pd.read_parquet(daily_path)
    if "gross" not in df.columns or "cost" not in df.columns:
        raise ContractError("not_found", t("Allocation daily table is missing gross/cost columns."))
    idx = pd.to_datetime(df["date"])
    gross_s = pd.Series(df["gross"].to_numpy(dtype=np.float64), index=idx)
    cost_s = pd.Series(df["cost"].to_numpy(dtype=np.float64), index=idx)
    annual = float((run.get("metrics") or {}).get("unionAnnualization") or 252.0)
    rf_spec = run.get("riskFreeSpec") or _risk_free_spec((run.get("settings") or {}).get("params") or {}, {})
    rate = W.risk_free_per_bar(rf_spec, idx, annual, decisions=df["decisionAt"] if "decisionAt" in df else None)
    return W.cost_sensitivity_from_daily(gross_s, cost_s, mults, annual=annual, risk_free=rate)


async def publish_allocation_run(
    run: dict[str, Any],
    args: dict[str, Any],
    services,
    *,
    source_kind: str = "run",
    extra_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Publish a completed Allocation run's period weights into the 3-table immutable snapshot library."""
    if run.get("state") != COMPLETED:
        raise ContractError("conflict", t("Only a completed allocation run can be published."))
    run_dir = services.run_store.run_dir(run["id"])
    target = services.run_store.cell_dir(run["id"], args["cell"]) if args.get("cell") is not None else run_dir
    periods_path = target / "tables" / "periods.parquet"
    if not periods_path.is_file():
        raise ContractError("not_found", t("Allocation periods table for this run is missing."))
    periods_df = await asyncio.to_thread(pd.read_parquet, periods_path)
    weight_cols = [c for c in periods_df.columns if c.startswith("w:")]

    if "availableAt" not in periods_df or periods_df["availableAt"].isna().any():
        raise ContractError("no_data", t("Recalculate the allocation to obtain a verified availability time."))
    eff_params = (run.get("effectiveSettings") or run["settings"])["params"]
    pool = eff_params.get("pool") or []
    # Hard guard: NEVER auto-publish unpublished workspace strategies; explicitly ask the user to publish first.
    unpublished_ws = [
        str(r.get("name") or r.get("strategyObjectId"))
        for r in pool
        if isinstance(r, dict) and r.get("strategyObjectId") and not r.get("versionId")
    ]
    if not unpublished_ws:
        for ref in run.get("workspaceStrategyRefs") or []:
            if isinstance(ref, dict) and ref.get("strategyObjectId"):
                unpublished_ws.append(str(ref.get("name") or ref["strategyObjectId"]))
    if unpublished_ws:
        raise ContractError(
            "conflict",
            t(
                "Publish the referenced workspace strategy ({names}) before publishing this Allocation snapshot.",
                names=", ".join(dict.fromkeys(unpublished_ws)),
            ),
            {"unpublishedStrategies": list(dict.fromkeys(unpublished_ws))},
        )
    identities = {r["ticker"]: r.get("instrumentId") or r.get("versionId") or r["ticker"] for r in pool}
    freq = str(eff_params.get("frequency") or "monthly")
    _HORIZON_DAYS = {"daily": 2, "weekly": 10, "monthly": 35, "quarterly": 100, "yearly": 370}
    horizon_td = pd.Timedelta(days=_HORIZON_DAYS.get(freq, 35))
    records_list = periods_df.to_dict(orient="records")
    rows = []
    for idx_rec, rec in enumerate(records_list):
        held_from = str(rec["heldFrom"])[:10]
        avail_ts = pd.Timestamp(rec["availableAt"])
        if avail_ts.tzinfo is None:
            avail_ts = avail_ts.tz_localize("UTC")
        if idx_rec + 1 < len(records_list):
            next_avail = pd.Timestamp(records_list[idx_rec + 1]["availableAt"])
            if next_avail.tzinfo is None:
                next_avail = next_avail.tz_localize("UTC")
            valid_until = next_avail
        else:
            valid_until = avail_ts + horizon_td
        for col in weight_cols:
            rows.append({
                "date": held_from,
                "instrument": identities.get(col[2:], col[2:]),
                "symbol": col[2:],
                "field": "weight",
                "value": float(rec[col]),
                "availableAt": avail_ts,
                "validUntil": valid_until,
            })
    frame = pd.DataFrame(rows) if rows else pd.DataFrame(columns=["date", "instrument", "field", "value", "availableAt", "validUntil"])
    src_dir = run_dir / "source"
    return services.library.publish_from_frame(
        kind="allocation",
        name=args.get("name") or run.get("name"),
        item_id=args.get("itemId"),
        values=frame,
        source_kind=source_kind,
        object_id=run.get("objectId"),
        run_id=run["id"],
        workspace_id=run.get("workspaceId"),
        freeze_id=run.get("freezeId"),
        currency=((run.get("settings") or {}).get("params") or {}).get("currency", "USD"),
        net_of_cost=True,
        meta={
            "settings": run.get("settings") or {},
            "entry": run.get("entry") or "allocation.py",
            "cell": args.get("cell"),
            "metrics": run.get("metrics") or {},
            "note": args.get("note"),
            **(extra_meta or {}),
        },
        source_dir=src_dir if src_dir.is_dir() else None,
        report=run.get("sections"),
    )
