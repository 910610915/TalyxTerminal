"""CFD 3-tier execution data preparation: real tick quotes, M1 bars, same-server FX triangulation, and FX rate freezing."""
from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from vocabulary.instruments import MarketInstrument, market_data_series

from . import market_inputs as M
from .materials import ExportFiles, Materials, acquire, plain, read_selection, release, run_task


def _no_quotes_error(symbol: str, since_day: str, until_day: str) -> ContractError:
    return ContractError(
        "no_data",
        t(
            "No real tick quote data available for {symbols} ({since} to {until}). Switch CFD execution mode to 1-minute OHLC or Strategy bars (coarse), or choose a range with tick history.",
            symbols=symbol,
            since=since_day,
            until=until_day,
        ),
    )


async def freeze_quote_files(ctx, sources, since_ms, until_ms, directory, *, owner="quant-quotes"):
    """Export immutable monthly quote-tick Parquet files from Market (`data="quotes"`, `fill="missing"`) and freeze them via `os.link` hardlinks.

    Hardlinking lets parameter sweep cells and re-runs share the same monthly Parquet files on disk without copying bytes.
    Returns `{native_instrument_id: [frozen_file_path, ...]}`. Raises `ContractError("no_data", ...)` naming the missing
    symbol and date range when real quote ticks cannot be obtained.
    """
    from ..native.cfd_execution import freeze_quote_file

    since_day = datetime.fromtimestamp(int(since_ms) / 1000, UTC).strftime("%Y-%m-%d")
    until_day = datetime.fromtimestamp(int(until_ms) / 1000, UTC).strftime("%Y-%m-%d")
    frozen = {}
    quote_root = Path(directory) / "quotes"
    held = []
    try:
        for source in sources:
            inst = source["instrument"]
            if inst.get("marketType") != "cfd":
                continue
            native_id = source["nativeInstrument"]
            try:
                reply = plain(await run_task(ctx, "market.export", {
                    "symbols": [inst["instrumentId"]],
                    "data": "quotes",
                    "start": M.timestamp(since_ms),
                    "end": M.timestamp(until_ms),
                    "fill": "missing",
                }))
            except ContractError as exc:
                if exc.code == "no_data":
                    raise _no_quotes_error(inst["displaySymbol"], since_day, until_day) from exc
                raise
            files = reply.get("files") or []
            if not files:
                raise _no_quotes_error(inst["displaySymbol"], since_day, until_day)
            target_dir = quote_root / re.sub(r"[^A-Za-z0-9_.-]", "_", native_id)
            paths = []
            for idx, entry in enumerate(sorted(files, key=lambda item: int((item.get("range") or {}).get("start") or 0))):
                if entry.get("rows") == 0:
                    continue
                artifact = entry.get("artifact") or {}
                src_path = artifact.get("path") or entry.get("path")
                if not src_path and artifact:
                    kept = await acquire(ctx, artifact, owner, held)
                    src_path = kept.get("path")
                if not src_path:
                    continue
                src = Path(src_path)
                dst_name = artifact.get("name") or f"{idx:04d}_{src.name}"
                dst = freeze_quote_file(src, target_dir / dst_name)
                paths.append(str(dst))
            if not paths:
                raise _no_quotes_error(inst["displaySymbol"], since_day, until_day)
            frozen[native_id] = paths
        return frozen
    finally:
        if held:
            await release(ctx, held, owner)


def _collect_needed_cfd_currencies(sources, acct: str):
    from ..native.cfd_execution import SWAP_CURRENCY_SYMBOL

    needed = {}
    by_venue_sources = {}
    for source in sources:
        inst = source["instrument"]
        if inst.get("marketType") != "cfd":
            continue
        cfd = source.get("cfd") or {}
        venue_id = inst.get("venueId") or ""
        sym_key = inst.get("symbol") or inst.get("displaySymbol")
        if sym_key:
            by_venue_sources.setdefault(venue_id.lower(), {})[sym_key] = inst
        ccys = [
            cfd.get("currencyProfit"),
            cfd.get("currencyMargin"),
            cfd.get("tickValueCurrency"),
            inst.get("quote"),
            inst.get("currency"),
        ]
        if inst.get("assetClass") == "fx" or int(cfd.get("swapMode") or 0) == SWAP_CURRENCY_SYMBOL:
            ccys.extend([cfd.get("currencyBase"), inst.get("base")])
        for ccy in ccys:
            code = (ccy or "").strip().upper()
            if code and code != acct:
                needed.setdefault(venue_id, set()).add(code)
    return needed, by_venue_sources


async def _find_or_search_fx_pair(ctx, venue_id: str, by_symbol: dict, src: str, dst: str):
    from ..native.cfd_execution import find_fx_pair

    pair = find_fx_pair(src, dst, by_symbol)
    if pair is not None:
        return pair
    for query in (f"{src}{dst}", f"{dst}{src}"):
        found = plain(await ctx.call("market.instruments.search", {"query": f"{venue_id}:{query}", "limit": 20}))
        for entry in found.get("results") or found.get("records") or found.get("items") or []:
            item = entry["instrument"] if isinstance(entry, dict) and "instrument" in entry else entry
            if isinstance(item, dict) and (item.get("venueId") or "").lower() == venue_id.lower():
                sym_key = item.get("symbol") or item.get("displaySymbol")
                if sym_key:
                    by_symbol[sym_key] = item
    return find_fx_pair(src, dst, by_symbol)


def _fx_pair_entry(by_symbol: dict, pair: tuple[str, bool], src: str, dst: str) -> dict:
    sym, invert = pair
    fx_inst = by_symbol[sym]
    base_ccy = (fx_inst.get("base") or (dst if invert else src)).strip().upper()
    quote_ccy = (fx_inst.get("quote") or (src if invert else dst)).strip().upper()
    return {
        "instrument": fx_inst,
        "symbol": sym,
        "base": base_ccy,
        "quote": quote_ccy,
        "from": src,
        "to": dst,
        "invert": invert,
    }


async def resolve_cfd_fx_pairs(ctx, sources, account_currency):
    """Verify and resolve same-server FX conversion pairs for CFD instruments whose profit, margin, quote or FX base currency differs from `account_currency`.

    Raises `ContractError('not_found', ...)` if a required same-server cross pair is unavailable.
    """
    acct = (account_currency or "USD").strip().upper()
    needed, by_venue_sources = _collect_needed_cfd_currencies(sources, acct)
    resolved = {}
    for venue_id, currencies in needed.items():
        by_symbol = dict(by_venue_sources.get(venue_id.lower(), {}))
        for code in sorted(currencies):
            pair = await _find_or_search_fx_pair(ctx, venue_id, by_symbol, code, acct)
            if pair is not None:
                resolved[(venue_id, code)] = _fx_pair_entry(by_symbol, pair, code, acct)
                continue
            if code != "USD" and acct != "USD":
                leg1 = await _find_or_search_fx_pair(ctx, venue_id, by_symbol, code, "USD")
                leg2 = await _find_or_search_fx_pair(ctx, venue_id, by_symbol, "USD", acct)
                if leg1 is not None and leg2 is not None:
                    resolved[(venue_id, code, "USD")] = _fx_pair_entry(by_symbol, leg1, code, "USD")
                    resolved[(venue_id, "USD", acct)] = _fx_pair_entry(by_symbol, leg2, "USD", acct)
                    continue
            raise ContractError(
                "not_found",
                t("Missing cross-currency conversion pair on {venue} for {src} to {dst}.", venue=venue_id, src=code, dst=acct),
                {"venue": venue_id, "from": code, "to": acct},
            )
    return resolved


async def freeze_cfd_fx_rates(ctx, fx_pairs, sources, since_ms, until_ms, directory, *, selections_out=None):
    """Freeze historical close rates for resolved CFD cross-currency conversion pairs into `cfd-fx-rates.parquet`.

    Returns `{"path": <parquet_path>, "first": {symbol: float}, "latest": {symbol: float}, "pairs": [...]}` or `None` when no cross-currency pairs are needed.
    """
    if not fx_pairs:
        return None
    by_inst_id = {src["instrument"]["instrumentId"]: src["nativeInstrument"] for src in sources}
    bars_path = Path(directory) / "bars.parquet"
    bars_df = await asyncio.to_thread(pd.read_parquet, bars_path, columns=["instrument", "ts_event", "close"]) if bars_path.is_file() else None
    rows_sym, rows_ts, rows_rate = [], [], []
    first, latest, pairs_meta = {}, {}, []
    seen = set()
    padded_since = max(0, int(since_ms) - 7 * 86_400_000)
    for info in fx_pairs.values():
        fx_inst = info["instrument"]
        sym = info["symbol"]
        if sym in seen:
            continue
        seen.add(sym)
        pairs_meta.append({
            "symbol": sym,
            "base": info.get("base"),
            "quote": info.get("quote"),
            "from": info.get("from"),
            "to": info.get("to"),
            "invert": bool(info.get("invert", False)),
        })
        inst_id = fx_inst["instrumentId"]
        if bars_df is not None and inst_id in by_inst_id:
            sub = bars_df[bars_df["instrument"] == by_inst_id[inst_id]]
            if len(sub):
                ts_vals = sub["ts_event"].astype("int64").tolist()
                px_vals = sub["close"].astype(float).tolist()
                rows_sym.extend([sym] * len(ts_vals))
                rows_ts.extend(ts_vals)
                rows_rate.extend(px_vals)
                first[sym] = float(px_vals[0])
                latest[sym] = float(px_vals[-1])
                continue
        obs, used_tf = [], None
        for tf in ("1d", "1h"):
            try:
                obs = await M.observations(ctx, fx_inst, "ohlcv", padded_since, int(until_ms), timeframe=tf)
            except ContractError:
                obs = []
            if obs:
                used_tf = tf
                break
        if not obs:
            raise ContractError("no_data", t("{displaySymbol}: Market has no prices for FX conversion pair in the selected range.", displaySymbol=sym))
        if selections_out is not None and used_tf is not None:
            selections_out.append({"instrument": fx_inst, "series": M.price_series(fx_inst, used_tf, False)})
        sym_rates = []
        for row in obs:
            px = float(row["close"])
            if px > 0:
                rows_sym.append(sym)
                rows_ts.append(int(row["time"]))
                rows_rate.append(px)
                sym_rates.append(px)
        if sym_rates:
            first[sym] = float(sym_rates[0])
            latest[sym] = float(sym_rates[-1])
    if not rows_ts:
        return None
    fx_path = Path(directory) / "cfd-fx-rates.parquet"
    table = pa.table({
        "symbol": pa.array(rows_sym, type=pa.string()),
        "ts_ns": pa.array(rows_ts, type=pa.int64()),
        "rate": pa.array(rows_rate, type=pa.float64()),
    })
    await asyncio.to_thread(pq.write_table, table, fx_path)
    return {"path": str(fx_path), "first": first, "latest": latest, "pairs": pairs_meta}


async def freeze_m1_bars(ctx, cfd_sources, since_ms, until_ms, directory, owner, *, selections_out=None, revisions_out=None):
    """Capture 1-minute bars (preserving `spread` when present) for M1 execution mode when the strategy timeframe is coarser than `1m`.

    Raises `ContractError("no_data", ...)` if any CFD symbol has no 1-minute OHLC bars in the selected range rather than
    silently falling back to compressing coarse strategy bars.
    """
    since_day = datetime.fromtimestamp(int(since_ms) / 1000, UTC).strftime("%Y-%m-%d")
    until_day = datetime.fromtimestamp(int(until_ms) / 1000, UTC).strftime("%Y-%m-%d")
    m1_selections = [
        {"instrument": src["instrument"], "series": M.price_series(src["instrument"], "1m", False)}
        for src in cfd_sources
    ]
    captured = await Materials(ctx).capture({
        "market": {"selections": m1_selections, "since": int(since_ms), "until": int(until_ms), "allowEmpty": True}
    }, owner)
    try:
        by_series = {item["series"]["seriesId"]: item for item in captured["manifest"]["selections"]}
        m1_path = Path(directory) / "m1-bars.parquet"
        writer = None
        written_rows = 0
        missing = []
        with ExportFiles() as exports:
            for src, sel in zip(cfd_sources, m1_selections, strict=True):
                item = by_series[sel["series"]["seriesId"]]
                if not item["coverage"]["exportedRows"]:
                    missing.append(src["instrument"]["displaySymbol"])
                    continue
                frame = await asyncio.to_thread(read_selection, item, exports)
                if not len(frame):
                    missing.append(src["instrument"]["displaySymbol"])
                    continue
                default_spread = float((src.get("cfd") or {}).get("spread") or 0.0)
                spreads = frame["spread"].astype(float).to_numpy() if "spread" in frame.columns else np.full(len(frame), default_spread, dtype=float)
                open_ns = frame["time"].astype("int64").to_numpy() * 1_000_000
                out = pd.DataFrame({
                    "instrument": src["nativeInstrument"],
                    "open_ns": open_ns,
                    "ts_event": open_ns,
                    "ts_init": frame["closeNs"].astype("int64").to_numpy(),
                    "open": frame["open"].astype(float).to_numpy(),
                    "high": frame["high"].astype(float).to_numpy(),
                    "low": frame["low"].astype(float).to_numpy(),
                    "close": frame["close"].astype(float).to_numpy(),
                    "volume": frame["volume"].astype(float).to_numpy(),
                    "spread": spreads,
                })
                table = pa.Table.from_pandas(out, preserve_index=False)
                if writer is None:
                    writer = pq.ParquetWriter(m1_path, table.schema)
                writer.write_table(table)
                written_rows += len(out)
        if writer is not None:
            writer.close()
        if missing or written_rows == 0:
            m1_path.unlink(missing_ok=True)
            names = ", ".join(missing) if missing else ", ".join(src["instrument"]["displaySymbol"] for src in cfd_sources)
            raise ContractError(
                "no_data",
                t(
                    "No 1-minute OHLC bars available for {symbols} ({since} to {until}). Switch CFD execution mode to Strategy bars (coarse) or choose a range with 1m history.",
                    symbols=names,
                    since=since_day,
                    until=until_day,
                ),
            )
        if selections_out is not None:
            selections_out.extend(m1_selections)
        if revisions_out is not None:
            for item in captured["manifest"]["selections"]:
                revisions_out[item["series"]["seriesId"]] = item["version"]
        return str(m1_path)
    finally:
        await release(ctx, captured["references"], owner)


async def prepare_cfd_artifacts(ctx, cfd_sources, settings, account, timeframe, exec_mode, since, until, directory, params_run_id, frozen_selections, frozen_revisions):
    """Prepare CFD FX rates and 3-tier execution artifacts (`ticks` quote files, `m1` bars, or `bars` mode) and record their revisions."""
    if not cfd_sources:
        return None, None, None, None
    acct_ccy = (settings.get("run") or {}).get("currency") or account.get("currency") or "USD"
    fx_pairs = await resolve_cfd_fx_pairs(ctx, cfd_sources, acct_ccy)
    fx_selections = []
    fx_rates = await freeze_cfd_fx_rates(ctx, fx_pairs, cfd_sources, since, until, directory, selections_out=fx_selections)
    if fx_selections:
        fx_revs = await M.revisions(ctx, fx_selections, until)
        for sel in fx_selections:
            sid = sel["series"]["seriesId"]
            frozen_selections[sid] = sel
            if sid in fx_revs:
                frozen_revisions[sid] = fx_revs[sid]["revision"]
    quote_files = None
    m1_bars_path = None
    if exec_mode == "ticks":
        quote_files = await freeze_quote_files(ctx, cfd_sources, since, until, directory, owner=params_run_id)
        quote_sels = [
            {"instrument": src["instrument"], "series": market_data_series(MarketInstrument.from_wire(src["instrument"]), "quotes").to_dict()}
            for src in cfd_sources
        ]
        q_revs = await M.revisions(ctx, quote_sels, until)
        for sel in quote_sels:
            sid = sel["series"]["seriesId"]
            frozen_selections[sid] = sel
            if sid in q_revs:
                frozen_revisions[sid] = q_revs[sid]["revision"]
    elif exec_mode == "m1" and timeframe != "1m":
        m1_selections, m1_revs = [], {}
        m1_bars_path = await freeze_m1_bars(
            ctx,
            cfd_sources,
            since,
            until,
            directory,
            params_run_id,
            selections_out=m1_selections,
            revisions_out=m1_revs,
        )
        for sel in m1_selections:
            frozen_selections[sel["series"]["seriesId"]] = sel
        frozen_revisions.update(m1_revs)
    return quote_files, m1_bars_path, fx_rates, acct_ccy
