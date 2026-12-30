"""Live cross-exchange aggregate streaming (``market.aggregate_session``)."""

from __future__ import annotations

import asyncio
import contextlib
import math
from collections.abc import AsyncIterator
from typing import Any

import numpy as np
from talyx_sdk.i18n import t

from vocabulary.identity import normalize_timeframe, timeframe_nanoseconds

from .. import liquidation_synthesis
from ..common import DAY_NS, NS, MarketError, now_ns
from ..microstructure_parts import daily_store
from .history import (
    _contract_unit_price,
    _find_matching_perp_contracts,
    _read_contract_oi_buckets,
    read_crypto_aggregate_series_with_context,
)
from .normalize import (
    CollisionHysteresis,
    _coingecko_spot_prices,
    resolve_coin_from_request,
    resolve_price_collisions,
)
from .snapshot import _collapse_entries_by_venue, _snapshot_entries_from_market


def _pick_venue_oi_timeframe(market, vid: str, clean: dict[str, Any]) -> str | None:
    """Pick the finest venue-supported ``open_interest`` history timeframe instead of hardcoding ``5m``."""
    cov_row = market.registry.row(vid, clean, "open_interest")
    if cov_row is None:
        return "5m"
    periods = cov_row.get("periods") or ()
    avail = [p["timeframe"] for p in periods if isinstance(p, dict) and p.get("timeframe")]
    if not avail:
        return None
    for pref in ("5m", "15m", "30m", "1h", "4h", "1d"):
        if pref in avail:
            return pref
    avail.sort(key=lambda tf: timeframe_nanoseconds(tf) or DAY_NS)
    return avail[0]


async def _poll_local_sum_contracts(
    market,
    coin: str,
    contracts_by_venue: dict[str, list[dict[str, Any]]],
    metric: str,
    bucket_open: int,
    step_ns: int,
) -> list[dict[str, Any]]:
    """Lightweight per-symbol poll via ``registry.call`` for ONLY this coin's included contracts (MK-H3 & MS-H2).

    Never triggers a 400-symbol exchange-wide board refresh and always honors rate limits & cooldowns.
    """
    from ..routing import QUOTES, in_worker
    from ..sources import crypto_derivatives
    from ..sources.base import Target

    out: list[dict[str, Any]] = []
    cur_now = now_ns()

    async def _poll_one(vid: str, contract: dict[str, Any]) -> dict[str, Any] | None:
        clean = {k: v for k, v in contract.items() if not k.startswith("_")}
        c_unit_px = await in_worker(_contract_unit_price, market, contract)
        c_scale = float(contract.get("_unitScale") or 1.0)
        c_ref_px = (c_unit_px * c_scale) if c_unit_px is not None else None
        entry = market.registry.entries.get(vid)
        can_call = entry is not None and market.registry.usable(entry)
        oi_tf = _pick_venue_oi_timeframe(market, vid, clean) if can_call else None

        if metric == "open_interest":
            oi_usd: float | None = None
            if can_call and oi_tf is not None:
                oi_step = timeframe_nanoseconds(oi_tf) or (300 * NS)
                oi_lookback = max(step_ns, 6 * oi_step)
                try:
                    hist = await market.registry.call(
                        vid,
                        "history",
                        Target(clean, []),
                        "open_interest",
                        oi_tf,
                        "last",
                        max(0, cur_now - oi_lookback),
                        cur_now,
                        priority=QUOTES,
                    )
                    if hist and len(hist.columns.get("time", ())):
                        vq = hist.columns.get("valueQuote")
                        vv = hist.columns.get("value")
                        if vq is not None and len(vq) and np.isfinite(vq[-1]):
                            oi_usd = float(vq[-1])
                        elif vv is not None and len(vv) and np.isfinite(vv[-1]) and c_ref_px:
                            oi_usd = float(vv[-1]) * c_ref_px
                except MarketError:
                    pass
            if oi_usd is not None and c_unit_px is not None:
                return {
                    "coin": coin,
                    "venueId": vid,
                    "instrumentId": clean.get("instrumentId"),
                    "symbol": clean.get("symbol"),
                    "unitPrice": c_unit_px,
                    "oiUsd": oi_usd,
                    "funding8h": None,
                }
            return None

        # funding_rate
        f8_dec: float | None = None
        if can_call:
            try:
                hist = await market.registry.call(
                    vid,
                    "history",
                    Target(clean, []),
                    "funding_rate",
                    None,
                    "last",
                    max(0, cur_now - 24 * 3600 * NS),
                    cur_now,
                    priority=QUOTES,
                )
                if hist and len(hist.columns.get("rate", ())):
                    r = float(hist.columns["rate"][-1])
                    iv_col = hist.columns.get("intervalHours")
                    iv = (
                        float(iv_col[-1])
                        if (iv_col is not None and len(iv_col) and np.isfinite(iv_col[-1]))
                        else 8.0
                    )
                    r8 = crypto_derivatives.normalize_funding_8h(r, iv)
                    if math.isfinite(r8):
                        f8_dec = r8
            except MarketError:
                pass
        if f8_dec is not None and c_unit_px is not None:
            weight_tf = oi_tf or "5m"
            weight_step = timeframe_nanoseconds(weight_tf) or (300 * NS)
            oi_buckets, _fb = await _read_contract_oi_buckets(
                market,
                clean,
                contract,
                weight_tf,
                weight_step,
                max(0, bucket_open - 2 * max(step_ns, weight_step)),
                cur_now,
                "none",
            )
            return {
                "coin": coin,
                "venueId": vid,
                "instrumentId": clean.get("instrumentId"),
                "symbol": clean.get("symbol"),
                "unitPrice": c_unit_px,
                "oiUsd": oi_buckets[max(oi_buckets)][0] if oi_buckets else 0.0,
                "funding8h": f8_dec,
            }
        return None

    tasks = [
        _poll_one(vid, contract)
        for vid in sorted(contracts_by_venue)
        for contract in contracts_by_venue[vid]
    ]
    if not tasks:
        return out
    results = await asyncio.gather(*tasks, return_exceptions=True)
    for res in results:
        if isinstance(res, dict):
            out.append(res)
    return out


def _select_contracts_for_live(
    by_venue: dict[str, list[dict[str, Any]]],
    included_venues: list[str],
    included_contracts: dict[str, list[str]],
) -> dict[str, list[dict[str, Any]]]:
    """Filter venue contracts to the EXACT ``includedContracts`` set summed in history (MK-C5)."""
    out: dict[str, list[dict[str, Any]]] = {}
    for vid in included_venues:
        all_c = by_venue.get(vid) or []
        if not all_c:
            continue
        wanted_ids = set(included_contracts.get(vid) or ())
        if wanted_ids:
            picked = [c for c in all_c if c.get("instrumentId") in wanted_ids]
            if picked:
                out[vid] = picked
                continue
        out[vid] = all_c
    return out


def _has_active_recording_covering(market, contracts_by_venue: dict[str, list[dict[str, Any]]], bucket_open: int, bucket_close: int) -> bool:
    """Return True iff every included venue has active tick coverage over ``[bucket_open, bucket_close)``."""
    from ..store import Spans

    if len(contracts_by_venue) < 2:
        return False
    for contracts in contracts_by_venue.values():
        for c in contracts:
            spans = daily_store.tick_covered_spans(market, c, start=bucket_open, end=bucket_close)
            if not spans:
                return False
            tagged = [[a, b, "have"] for a, b in spans]
            if Spans.missing(tagged, bucket_open, bucket_close):
                return False
    return True


async def _stream_local_sum_liquidations(
    market,
    contracts_by_venue: dict[str, list[dict[str, Any]]],
    tf: str,
    last_bucket_ref: list[int | None],
    *,
    poll_interval_s: float = 15.0,
) -> AsyncIterator[dict[str, Any]]:
    """Subscribe to real live venue liquidation WS streams (or verified active recording spans) (MK-C4).

    - Prefers real-time venue liquidation WS streams across all included venues.
    - If WS streams are not registered on all included venues, checks whether active local recording
      (``tick_covered_spans`` / ``exchange_spans``) actually covers the current bucket across all
      included venues and emits only genuinely covered bucket totals.
    - If NEITHER live WS streams NOR active recordings cover the current bucket, emits ``history_only``
      and NEVER fabricates ``longUsd=0.0, shortUsd=0.0`` bars!
    """
    from ..routing import in_worker
    from ..sources.base import Target

    live_targets: list[tuple[str, Any, dict[str, Any]]] = []
    venues_with_live: set[str] = set()
    for vid, contracts in sorted(contracts_by_venue.items()):
        entry = market.registry.entries.get(vid)
        if entry is None or not market.registry.usable(entry):
            continue
        if "live" not in (entry.descriptor.get("supports") or ()):
            continue
        cov_row = market.registry.row(vid, contracts[0], "liquidations", granularity="tick")
        if not cov_row or (cov_row.get("live") or "none") == "none":
            continue
        for c in contracts:
            clean = {k: v for k, v in c.items() if not k.startswith("_")}
            live_targets.append((vid, entry, clean))
        venues_with_live.add(vid)

    def _emit_point(b_open: int, l_val: float, s_val: float) -> dict[str, Any]:
        row = {"time": str(b_open), "longUsd": round(l_val, 2), "shortUsd": round(s_val, 2)}
        if last_bucket_ref[0] is None or b_open > last_bucket_ref[0]:
            last_bucket_ref[0] = b_open
            return {
                "type": "append",
                "columns": {"time": [row["time"]], "longUsd": [row["longUsd"]], "shortUsd": [row["shortUsd"]]},
                "revision": 0,
            }
        return {"type": "update", "row": row, "receivedAt": str(now_ns())}

    if len(venues_with_live) < len(contracts_by_venue) or len(venues_with_live) < 2:
        # Check whether active recording spans genuinely cover the current forming bucket across all venues.
        cur_ns = now_ns()
        b_open = liquidation_synthesis.bucket_open_of(cur_ns, tf)
        check_end = min(liquidation_synthesis.bucket_close_of(b_open, tf), max(b_open + 1, cur_ns))
        has_recording = await in_worker(
            _has_active_recording_covering, market, contracts_by_venue, b_open, check_end
        )
        if not has_recording:
            yield {
                "type": "status",
                "state": "history_only",
                "problem": None,
                "statusText": t("History only"),
                "statusDetail": t("Live cross-exchange liquidations require real-time streams or active recording on all included exchanges."),
                "since": str(now_ns()),
            }
            return
        yield {"type": "status", "state": "live", "problem": None, "since": str(now_ns())}
        while True:
            await asyncio.sleep(poll_interval_s)
            now_t = now_ns()
            cur_open = liquidation_synthesis.bucket_open_of(now_t, tf)
            cur_close = liquidation_synthesis.bucket_close_of(cur_open, tf)
            cov_end = min(cur_close, max(cur_open + 1, now_t))
            covered_now = await in_worker(
                _has_active_recording_covering, market, contracts_by_venue, cur_open, cov_end
            )
            if not covered_now:
                yield {
                    "type": "status",
                    "state": "history_only",
                    "problem": None,
                    "statusText": t("Recording stopped"),
                    "since": str(now_ns()),
                }
                return
            l_sum = 0.0
            s_sum = 0.0
            for contracts in contracts_by_venue.values():
                for c in contracts:
                    clean = {k: v for k, v in c.items() if not k.startswith("_")}
                    tkey = daily_store.liquidation_tick_key(clean)
                    ticks = await in_worker(market.store.read, tkey, cur_open, cur_close)
                    if ticks and len(ticks.get("time", ())):
                        t_not = np.asarray(ticks["notionalUsd"], dtype=np.float64)
                        t_side = np.asarray(ticks["side"])
                        finite = np.isfinite(t_not) & (t_not > 0)
                        l_sum += float(np.sum(t_not[finite & (t_side == "long")]))
                        s_sum += float(np.sum(t_not[finite & (t_side == "short")]))
            yield _emit_point(cur_open, l_sum, s_sum)

    queue: asyncio.Queue[tuple[str, str, dict[str, Any]]] = asyncio.Queue()
    connected_contracts: set[str] = set()
    all_contract_ids = {str(c.get("instrumentId") or f"{v}:{c.get('symbol')}") for v, _e, c in live_targets}

    async def _pump(vid: str, entry: Any, clean: dict[str, Any]) -> None:
        cid = str(clean.get("instrumentId") or f"{vid}:{clean.get('symbol')}")
        try:
            async for ev in entry.source.live(vid, Target(clean, []), "liquidations", None, "last", None):
                await queue.put((vid, cid, ev))
        except asyncio.CancelledError:
            raise
        except MarketError as exc:
            await queue.put((vid, cid, {"type": "gap", "problem": exc.problem()}))

    tasks = [asyncio.create_task(_pump(vid, entry, clean)) for vid, entry, clean in live_targets]
    cur_bucket: int | None = None
    cur_long = 0.0
    cur_short = 0.0
    was_live = False

    try:
        yield {"type": "status", "state": "connecting", "problem": None, "since": str(now_ns())}
        while True:
            cur_ns = now_ns()
            active_open = liquidation_synthesis.bucket_open_of(cur_ns, tf)
            active_close = liquidation_synthesis.bucket_close_of(active_open, tf)
            timeout_s = max(0.2, min((active_close - cur_ns) / 1e9 + 0.05, 15.0))
            try:
                _vid, cid, ev = await asyncio.wait_for(queue.get(), timeout=timeout_s)
            except TimeoutError:
                # Bucket rolled over while ALL live streams were genuinely connected -> emit completed bucket (may be 0.0).
                now_after = now_ns()
                if (
                    was_live
                    and connected_contracts == all_contract_ids
                    and cur_bucket is not None
                    and now_after >= liquidation_synthesis.bucket_close_of(cur_bucket, tf)
                ):
                    yield _emit_point(cur_bucket, cur_long, cur_short)
                    cur_bucket = liquidation_synthesis.bucket_open_of(now_after, tf)
                    cur_long = 0.0
                    cur_short = 0.0
                if all(task.done() for task in tasks):
                    yield {
                        "type": "status",
                        "state": "history_only",
                        "problem": None,
                        "statusText": t("Stream ended"),
                        "since": str(now_ns()),
                    }
                    return
                continue

            etype = ev.get("type")
            if etype == "subscribed":
                connected_contracts.add(cid)
                if connected_contracts == all_contract_ids and not was_live:
                    was_live = True
                    cur_bucket = liquidation_synthesis.bucket_open_of(now_ns(), tf)
                    cur_long = 0.0
                    cur_short = 0.0
                    yield {"type": "status", "state": "live", "problem": None, "since": str(now_ns())}
                continue
            if etype == "gap":
                connected_contracts.discard(cid)
                if was_live:
                    was_live = False
                    cur_bucket = None
                    cur_long = 0.0
                    cur_short = 0.0
                    yield {
                        "type": "status",
                        "state": "recovering",
                        "problem": ev.get("problem"),
                        "since": str(now_ns()),
                    }
                continue
            if etype in ("liquidation", "liquidations"):
                connected_contracts.add(cid)
                if connected_contracts == all_contract_ids and not was_live:
                    was_live = True
                    cur_bucket = liquidation_synthesis.bucket_open_of(now_ns(), tf)
                    cur_long = 0.0
                    cur_short = 0.0
                    yield {"type": "status", "state": "live", "problem": None, "since": str(now_ns())}
                if not was_live:
                    continue
                rows = [ev] if etype == "liquidation" else (ev.get("rows") or [])
                changed = False
                for item in rows:
                    if not isinstance(item, dict):
                        continue
                    try:
                        ts_ns = int(item["time"])
                        notional = float(item["notionalUsd"])
                    except (KeyError, TypeError, ValueError):
                        continue
                    side = str(item.get("side") or "").strip().lower()
                    if not math.isfinite(notional) or notional < 0 or side not in ("long", "short"):
                        continue
                    b_open = liquidation_synthesis.bucket_open_of(ts_ns, tf)
                    if cur_bucket is not None and b_open > cur_bucket:
                        yield _emit_point(cur_bucket, cur_long, cur_short)
                        cur_bucket = b_open
                        cur_long = 0.0
                        cur_short = 0.0
                    elif cur_bucket is None:
                        cur_bucket = b_open
                    elif b_open < cur_bucket:
                        continue
                    if side == "long":
                        cur_long += notional
                    else:
                        cur_short += notional
                    changed = True
                if changed and cur_bucket is not None:
                    yield _emit_point(cur_bucket, cur_long, cur_short)
    finally:
        for task in tasks:
            task.cancel()
        with contextlib.suppress(BaseException):
            await asyncio.gather(*tasks, return_exceptions=True)


async def aggregate_session(
    market,
    params: dict[str, Any],
    *,
    poll_interval_s: float = 15.0,
) -> AsyncIterator[dict[str, Any]]:
    """Live stream ``market.aggregate_session`` enforcing strict same-source & same-contract-set invariants.

    - Supports ``coin`` OR ``instrumentId`` (rejecting non-crypto instruments cleanly).
    - ``provider_aggregate`` polls ONLY that provider via ``registry.call`` (MS-H2).
    - ``local_sum`` for ``liquidations`` subscribes to real live WS streams (NEVER fabricating fake ``0.0`` bars, MK-C4).
    - ``local_sum`` for ``open_interest`` / ``funding_rate`` polls ONLY this coin's ``includedContracts``
      (eliminating the 15s 400-symbol board refresh & 800-disk-read storm, MK-H3 & MK-C5).
    """
    from ..routing import QUOTES, in_worker

    metric = str(params["metric"])
    tf = normalize_timeframe(str(params["timeframe"]))
    margin_scope = str(params.get("marginScope") or "all_perp")
    step_ns = timeframe_nanoseconds(tf) or DAY_NS

    try:
        coin = await in_worker(resolve_coin_from_request, market, params)
        page, included_contracts, session_meta = await read_crypto_aggregate_series_with_context(
            market,
            {
                "coin": coin,
                "metric": metric,
                "timeframe": tf,
                "marginScope": margin_scope,
                "fill": "await",
            },
        )
    except MarketError as exc:
        yield {
            "type": "status",
            "state": "failed",
            "problem": exc.problem(),
            "since": str(now_ns()),
        }
        return

    yield {"type": "replace", "page": page}
    mode = page["mode"]
    source_id = page["source"]
    included_venues: list[str] = [str(v) for v in (page.get("includedVenues") or ())]
    init_times = (page.get("columns") or {}).get("time") or []
    last_bucket_ref: list[int | None] = [int(init_times[-1]) if init_times else None]

    def _wire_point(row: dict[str, Any]) -> dict[str, Any]:
        row_ts = int(row["time"])
        if last_bucket_ref[0] is None or row_ts > last_bucket_ref[0]:
            last_bucket_ref[0] = row_ts
            return {"type": "append", "columns": {k: [v] for k, v in row.items()}, "revision": 0}
        return {"type": "update", "row": row, "receivedAt": str(now_ns())}

    if mode == "provider_aggregate":
        entry = market.registry.entries.get(source_id)
        if entry is None or not callable(getattr(entry.source, "aggregate_series", None)):
            yield {"type": "status", "state": "history_only", "problem": None, "since": str(now_ns())}
            return
        yield {"type": "status", "state": "live", "problem": None, "since": str(now_ns())}
        while True:
            await asyncio.sleep(poll_interval_s)
            try:
                cur_end = now_ns()
                cur_start = max(0, cur_end - 2 * step_ns)
                latest = await market.registry.call(
                    source_id, "aggregate_series", coin, metric, tf, cur_start, cur_end, margin_scope,
                    priority=QUOTES,
                )
                cols = (latest or {}).get("columns") or {}
                times = cols.get("time") or []
                if times:
                    row = {k: v[-1] for k, v in cols.items() if isinstance(v, list) and v}
                    yield _wire_point(row)
            except asyncio.CancelledError:
                raise
            except MarketError as exc:
                yield {"type": "status", "state": "recovering", "problem": exc.problem(), "since": str(now_ns())}
        return

    # local_sum mode
    if len(included_venues) < 2:
        yield {
            "type": "status",
            "state": "history_only",
            "problem": None,
            "statusText": page.get("statusText"),
            "statusDetail": page.get("statusDetail"),
            "since": str(now_ns()),
        }
        return

    by_venue_all = await in_worker(_find_matching_perp_contracts, market, coin, margin_scope)
    contracts_by_venue = _select_contracts_for_live(by_venue_all, included_venues, included_contracts)

    if metric == "liquidations":
        async for item in _stream_local_sum_liquidations(
            market, contracts_by_venue, tf, last_bucket_ref, poll_interval_s=poll_interval_s
        ):
            yield item
        return

    yield {"type": "status", "state": "live", "problem": None, "since": str(now_ns())}
    hysteresis = CollisionHysteresis(hold_seconds=30.0)
    fixed_set = set(included_venues)
    use_equal_weight = bool(session_meta.get("useEqualWeight"))
    wanted_contract_ids = {
        str(c["instrumentId"])
        for clist in contracts_by_venue.values()
        for c in clist
        if c.get("instrumentId")
    }

    while True:
        await asyncio.sleep(poll_interval_s)
        try:
            bucket_open = liquidation_synthesis.bucket_open_of(now_ns(), tf)
            # Poll ONLY this coin's exact included contracts via lightweight per-symbol calls (no 400-symbol storm!).
            polled = await _poll_local_sum_contracts(
                market, coin, contracts_by_venue, metric, bucket_open, step_ns
            )
            present_contracts = {str(e["instrumentId"]) for e in polled if e.get("instrumentId")}
            present_venues = {str(e["venueId"]) for e in polled}
            missing_contracts = wanted_contract_ids - present_contracts
            missing_venues = fixed_set - present_venues
            if missing_venues or missing_contracts:
                # Fall back to cached board snapshots WITHOUT triggering 24h disk reads (include_24h_oi_change=False).
                snap_entries, _cov = await in_worker(
                    _snapshot_entries_from_market, market, margin_scope, include_24h_oi_change=False
                )
                for e in snap_entries:
                    if e["coin"] != coin:
                        continue
                    vid = str(e["venueId"])
                    cid = str(e.get("instrumentId") or "")
                    if wanted_contract_ids:
                        if not cid or cid not in missing_contracts:
                            continue
                    elif vid not in missing_venues:
                        continue
                    if metric == "open_interest" and float(e.get("oiUsd") or 0.0) <= 0.0:
                        continue
                    if metric == "funding_rate" and e.get("funding8h") is None:
                        continue
                    polled.append(e)
                    if cid:
                        present_contracts.add(cid)
                        missing_contracts.discard(cid)
                    present_venues.add(vid)
                    missing_venues.discard(vid)
            if not polled:
                continue
            matching = _collapse_entries_by_venue(polled)
            cg_px, _ = await in_worker(_coingecko_spot_prices, market)
            _kept, ref_px, collisions = resolve_price_collisions(
                coin, matching, coingecko_price=cg_px.get(coin)
            )
            collided_ids = {c["venueId"] for c in collisions}
            stable_kept = [
                e for e in matching
                if not hysteresis.should_exclude(coin, e["venueId"], e["venueId"] in collided_ids)
            ]
            stable_venues = {str(e["venueId"]) for e in stable_kept}
            if stable_venues != fixed_set or not ref_px:
                continue
            if wanted_contract_ids and not (wanted_contract_ids <= present_contracts):
                continue
            if metric == "open_interest":
                oi_usd = sum(max(0.0, float(e.get("oiUsd") or 0.0)) for e in stable_kept)
                row: dict[str, Any] = {
                    "time": str(bucket_open),
                    "oiUsd": round(oi_usd, 2),
                    "oiCoin": round(oi_usd / ref_px, 6),
                }
            else:
                f_vals = [
                    (float(e["funding8h"]), max(0.0, float(e.get("oiUsd") or 0.0)))
                    for e in stable_kept
                    if e.get("funding8h") is not None
                ]
                if len(f_vals) < len(fixed_set):
                    continue
                all_have_oi = all(w > 0.0 for _f, w in f_vals)
                if use_equal_weight or not all_have_oi:
                    r8 = sum(f for f, _w in f_vals) / len(f_vals)
                else:
                    fw = sum(w for _f, w in f_vals)
                    r8 = sum(f * w for f, w in f_vals) / fw
                row = {"time": str(bucket_open), "rate8h": round(r8, 8)}
            yield _wire_point(row)
        except asyncio.CancelledError:
            raise
        except MarketError as exc:
            yield {"type": "status", "state": "recovering", "problem": exc.problem(), "since": str(now_ns())}
