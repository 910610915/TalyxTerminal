//! Unified `PricePointMatcher` shared by OHLC 3-leg, Magnifier sub-bars, and live Tick/Trade streams.
use std::collections::HashSet;

use crate::bar_data::BarMatrixData;
use crate::engine::SimulationCore;
use crate::ledger::{PortfolioLedger, QuoteVal};
use crate::rules::{execution_price, rel_tol, supports_funding, tick_size};
use crate::types::{
    InstrumentSpecRs, MarketKind, OrderRs, OrderSide, OrderStatus, OrderType, TimeInForce,
    TriggerBasis, DAY_NS,
};
use crate::venue::VenueEvent;

/// Invert `execution_price(..., is_maker=true, is_real_quote=false)` so a passive intraday limit
/// crossing a `limit_through_ticks` barrier fills at `order.limit_price` (NOT at `limit - n*tick`).
#[inline]
fn maker_base_price_for_limit(
    spec: &InstrumentSpecRs,
    side: OrderSide,
    limit_price: f64,
    cost_multiple: f64,
) -> f64 {
    match spec.market {
        MarketKind::Fx => {
            let abs_half = if spec.half_spread_abs > 0.0 {
                spec.half_spread_abs * cost_multiple
            } else {
                0.0
            };
            let bps_frac = if spec.half_spread_bps > 0.0 && cost_multiple > 0.0 {
                (spec.half_spread_bps * cost_multiple) / 10_000.0
            } else {
                0.0
            };
            let denom = 1.0 + side.sign() * bps_frac;
            if denom > 0.0 {
                (limit_price - side.sign() * abs_half) / denom
            } else {
                limit_price
            }
        }
        MarketKind::Mt5Cfd => {
            let full_spread = (if spec.half_spread_abs.is_finite() && spec.half_spread_abs >= 0.0 {
                spec.half_spread_abs * 2.0
            } else if spec.cfd_spread_points > 0.0 {
                let pt = if spec.cfd_point > 0.0 {
                    spec.cfd_point
                } else {
                    spec.price_tick
                };
                spec.cfd_spread_points * pt
            } else {
                0.0
            }) * cost_multiple;
            let bps_frac = if spec.half_spread_bps > 0.0 && cost_multiple > 0.0 {
                (spec.half_spread_bps * cost_multiple) / 10_000.0
            } else {
                0.0
            };
            let abs_shift = if spec.cfd_chart_mode == "bid" && full_spread > 0.0 {
                if side == OrderSide::Buy {
                    full_spread
                } else {
                    0.0
                }
            } else {
                0.5 * full_spread
            };
            let denom = 1.0 + side.sign() * bps_frac;
            if denom > 0.0 {
                (limit_price - side.sign() * abs_shift) / denom
            } else {
                limit_price
            }
        }
        _ => limit_price,
    }
}

/// Single matching core consuming price points and price segments uniformly across all modes.
pub struct PricePointMatcher;

impl PricePointMatcher {
    #[inline]
    pub fn eligible_bar(data: &BarMatrixData, order: &OrderRs, bar: usize) -> bool {
        if (bar as i64) < order.active_bar {
            return false;
        }
        if order.parent_id != 0 {
            return true;
        }
        order.created_time_ns <= data.bar_open_ns(bar, order.symbol_idx)
    }

    pub fn basis_ohlc(
        core: &SimulationCore,
        data: &BarMatrixData,
        bar: usize,
        sym: usize,
        basis: TriggerBasis,
    ) -> Result<(f64, f64, f64, f64), String> {
        let i = bar * data.n_syms + sym;
        let use_basis =
            if basis == TriggerBasis::Last || supports_funding(core.ledger.specs[sym].market) {
                basis
            } else {
                TriggerBasis::Last
            };
        let tuple = match use_basis {
            TriggerBasis::Last => (
                data.raw_open[i],
                data.raw_low[i],
                data.raw_high[i],
                data.raw_close[i],
            ),
            TriggerBasis::Mark => {
                let (Some(mo), Some(ml), Some(mh), Some(mc)) = (
                    data.mark_open.as_ref(),
                    data.mark_low.as_ref(),
                    data.mark_high.as_ref(),
                    data.mark_close.as_ref(),
                ) else {
                    return Err("Missing reference prices for basis Mark".to_string());
                };
                (mo[i], ml[i], mh[i], mc[i])
            }
            TriggerBasis::Index => {
                let (Some(io), Some(il), Some(ih), Some(ic)) = (
                    data.index_open.as_ref(),
                    data.index_low.as_ref(),
                    data.index_high.as_ref(),
                    data.index_close.as_ref(),
                ) else {
                    return Err("Missing reference prices for basis Index".to_string());
                };
                (io[i], il[i], ih[i], ic[i])
            }
        };
        Ok(tuple)
    }

    pub fn crossing_bar(
        core: &SimulationCore,
        data: &BarMatrixData,
        order: &OrderRs,
        bar: usize,
        start: f64,
        end: f64,
    ) -> Option<f64> {
        if order.order_type == OrderType::Market {
            return Some(0.0);
        }
        let side = order.side;
        let s = order.symbol_idx;
        let spec = &core.ledger.specs[s];
        let (first, last, limit, direction) = if order.order_type == OrderType::Limit {
            let day_ord = data.session_id(bar, s);
            let tick = tick_size(spec, start, day_ord);
            // `limit_through_ticks` is a passive queue-clearance trigger barrier only (never for
            // aggressive / marketable non-rested limits or newly converted StopLimits).
            // Marketable limits that exceeded `limit_price` after slippage/impact and rested back
            // onto the book (`requires_trade_through == true`) must trade through by at least 1 tick
            // past `min(limit_price, trade_through_ref_px)` (Buy) / `max(...)` (Sell).
            let (through_ticks, anchor_px) = if order.rested_on_book {
                let base_ticks = spec.limit_through_ticks.max(0);
                if order.requires_trade_through {
                    let anchor = if order.trade_through_ref_px > 0.0 {
                        match side {
                            OrderSide::Buy => order.limit_price.min(order.trade_through_ref_px),
                            OrderSide::Sell => order.limit_price.max(order.trade_through_ref_px),
                        }
                    } else {
                        order.limit_price
                    };
                    (base_ticks.max(1) as f64, anchor)
                } else {
                    (base_ticks as f64, order.limit_price)
                }
            } else {
                (0.0, order.limit_price)
            };
            let lim = anchor_px - side.sign() * through_ticks * tick;
            let (iv, ia) = (data.impact_vol_at(bar, s), data.impact_adv_at(bar, s));
            let rem = order.remaining_qty();
            let q1 = execution_price(
                spec,
                side,
                start,
                rem,
                iv,
                ia,
                true,
                core.config.cost_multiple,
                false,
            )
            .0;
            let q2 = execution_price(
                spec,
                side,
                end,
                rem,
                iv,
                ia,
                true,
                core.config.cost_multiple,
                false,
            )
            .0;
            (q1, q2, lim, -side.sign())
        } else {
            if order.order_type == OrderType::TrailingStop && order.trigger_price <= 0.0 {
                return None;
            }
            let lim = order.trigger_price;
            let dir = if order.order_type == OrderType::TakeProfit {
                -side.sign()
            } else {
                side.sign()
            };
            (start, end, lim, dir)
        };
        if !first.is_finite() || !last.is_finite() || !limit.is_finite() {
            return None;
        }
        let tol = rel_tol(first.abs().max(last.abs()).max(limit.abs()).max(1e-15));
        if direction * (first - limit) >= -tol {
            return Some(0.0);
        }
        if direction * (last - limit) < -tol {
            return None;
        }
        let span = last - first;
        if span.abs() <= 0.0 {
            return Some(0.0);
        }
        Some(((limit - first) / span).clamp(0.0, 1.0))
    }

    pub fn match_bar_order(
        core: &mut SimulationCore,
        data: &BarMatrixData,
        order_id: u64,
        bar: usize,
        price: f64,
        phase: u8,
    ) -> Result<bool, String> {
        if core
            .venue
            .convert_stop_limit_to_limit(order_id, core.config.lightweight)
        {
            return Ok(true);
        }
        let Some(ord_snap) = core.venue.find_open_order(order_id).cloned() else {
            return Ok(false);
        };
        if ord_snap.order_type == OrderType::Limit && !ord_snap.rested_on_book && ord_snap.post_only {
            if let Some(rej) = core.venue.reject_order_now(
                order_id,
                "post_only_would_cross",
                core.config.lightweight,
            ) {
                core.push_venue_event(VenueEvent::OrderRejected(rej));
                core.flush_terminal_orders_to_sink()?;
            }
            return Ok(false);
        }
        // Marketable / crossing Limits (rested_on_book == false, including newly converted StopLimits)
        // execute as Taker (paying taker fee + spread/slippage/impact), matching Tick mode.
        let is_maker = match ord_snap.order_type {
            OrderType::Limit => ord_snap.rested_on_book,
            OrderType::TakeProfit => true,
            _ => false,
        };
        let keep_open = ord_snap.order_type != OrderType::Market;
        core.try_fill_order(
            Some(data),
            order_id,
            bar as i64,
            price,
            phase,
            is_maker,
            keep_open,
            false,
            None,
        )
    }

    pub fn match_opening_bar(
        core: &mut SimulationCore,
        data: &BarMatrixData,
        bar: usize,
    ) -> Result<(), String> {
        let order_ids = core.venue.collect_open_order_ids_sorted(|_| true);
        for (_, oid) in order_ids {
            loop {
                let Some(ord) = core.venue.find_open_order(oid).cloned() else {
                    break;
                };
                let s = ord.symbol_idx;
                if !Self::eligible_bar(data, &ord, bar)
                    || !data.is_valid(bar, s)
                    || core.ledger.specs[s].volume_cap_pct.unwrap_or(0.0) > 0.0
                {
                    break;
                }
                if ord.order_type == OrderType::TrailingStop {
                    let (op_basis, _, _, _) = Self::basis_ohlc(core, data, bar, s, ord.trigger_basis)?;
                    let Some(updated) = core.venue.update_trailing_for_order(oid, op_basis) else {
                        break;
                    };
                    if updated.trigger_price <= 0.0 {
                        break;
                    }
                    if Self::crossing_bar(core, data, &updated, bar, op_basis, op_basis).is_none() {
                        break;
                    }
                    let fill_px = data.raw_open_at(bar, s);
                    Self::match_bar_order(core, data, oid, bar, fill_px, 1)?;
                    break;
                }
                let tb = if ord.order_type == OrderType::Limit {
                    TriggerBasis::Last
                } else {
                    ord.trigger_basis
                };
                let (op_basis, _, _, _) = Self::basis_ohlc(core, data, bar, s, tb)?;
                if Self::crossing_bar(core, data, &ord, bar, op_basis, op_basis).is_none() {
                    if ord.order_type == OrderType::Limit && !ord.rested_on_book {
                        core.venue.mark_order_rested(oid);
                    }
                    break;
                }
                let convert = ord.order_type == OrderType::StopLimit;
                let fill_px = data.raw_open_at(bar, s);
                Self::match_bar_order(core, data, oid, bar, fill_px, 1)?;
                if !convert {
                    break;
                }
            }
        }
        Ok(())
    }

    pub fn match_queued_bar(
        core: &mut SimulationCore,
        data: &BarMatrixData,
        bar: usize,
        phase: u8,
    ) -> Result<(), String> {
        let specs = &core.ledger.specs;
        let ledger = &core.ledger;
        let candidates = core.venue.collect_queued_candidates(
            phase,
            core.volume_caps,
            |s| specs[s].volume_cap_pct.unwrap_or(0.0) > 0.0,
            |s| ledger.net_qty_for_symbol(s),
        );
        if candidates.is_empty() {
            return Ok(());
        }
        for (_, oid) in candidates {
            let Some(ord) = core.venue.find_active_order(oid).cloned() else {
                continue;
            };
            if ord.status != OrderStatus::Open || !Self::eligible_bar(data, &ord, bar) {
                continue;
            }
            let s = ord.symbol_idx;
            if phase == 1 && core.ledger.specs[s].volume_cap_pct.unwrap_or(0.0) > 0.0 {
                continue;
            }
            if !data.is_valid(bar, s) {
                continue;
            }
            let px = if phase == 1 {
                data.raw_open_at(bar, s)
            } else {
                data.raw_close_at(bar, s)
            };
            core.try_fill_order(
                Some(data),
                oid,
                bar as i64,
                px,
                phase,
                false,
                false,
                false,
                None,
            )?;
        }
        Ok(())
    }

    /// Expire eligible IOC open orders at the end of a bar (shared by OHLC and Magnifier).
    pub fn expire_bar_ioc_orders(
        core: &mut SimulationCore,
        data: &BarMatrixData,
        bar: usize,
    ) -> Result<(), String> {
        let expired = core.venue.expire_matching_open_orders(
            |o| {
                o.tif == TimeInForce::Ioc
                    && Self::eligible_bar(data, o, bar)
                    && data.is_valid(bar, o.symbol_idx)
            },
            "ioc_expired",
            core.config.lightweight,
        );
        for exp in expired {
            core.push_venue_event(VenueEvent::OrderStatusLegacy(exp));
        }
        core.flush_terminal_orders_to_sink()
    }

    /// Unified 3-leg price-segment traversal used by BOTH `intraday_ohlc` and `intraday_magnifier`.
    /// Returns `Ok(true)` if margin liquidation aborted the bar.
    #[allow(clippy::too_many_arguments)]
    pub fn advance_price_segment(
        core: &mut SimulationCore,
        data: &BarMatrixData,
        bar: usize,
        active_syms: &[usize],
        last_path: &[[f64; 4]],
        mark_path: Option<&[[f64; 4]]>,
        index_path: Option<&[[f64; 4]]>,
        leg: usize,
        is_magnifier: bool,
        started_sides: Option<&[(bool, bool)]>,
        mut sub_filled: Option<&mut HashSet<u64>>,
        raw: &mut Vec<QuoteVal>,
        marks: &mut Vec<QuoteVal>,
    ) -> Result<bool, String> {
        let active_set: HashSet<usize> = active_syms.iter().copied().collect();
        let use_mark_flags = core.use_mark_by_sym.clone();

        let interpolate_raw = |base: &[QuoteVal], progress: f64| -> Vec<QuoteVal> {
            let mut q = base.to_vec();
            for &s in active_syms {
                let v = last_path[s];
                q[s] = QuoteVal::from_single(v[leg] + progress * (v[leg + 1] - v[leg]));
            }
            q
        };
        let interpolate_marks =
            |base_marks: &[QuoteVal], progress: f64, raw_q: &[QuoteVal]| -> Vec<QuoteVal> {
                let mut out = raw_q.to_vec();
                for (k, q) in out.iter_mut().enumerate() {
                    if use_mark_flags[k]
                        && !active_set.contains(&k)
                        && base_marks[k].last.is_finite()
                        && base_marks[k].last > 0.0
                    {
                        *q = base_marks[k];
                    }
                }
                if let Some(mp) = mark_path {
                    for &s in active_syms {
                        if use_mark_flags[s] {
                            let v = mp[s];
                            out[s] = QuoteVal::from_single(v[leg] + progress * (v[leg + 1] - v[leg]));
                        }
                    }
                }
                out
            };

        let blocked_by_coarse_tp = |o: &OrderRs| -> bool {
            !is_magnifier
                && o.order_type == OrderType::TakeProfit
                && started_sides.is_some_and(|ss| {
                    let (had_long, had_short) =
                        ss.get(o.symbol_idx).copied().unwrap_or((false, false));
                    match o.side {
                        OrderSide::Sell => !had_long,
                        OrderSide::Buy => !had_short,
                    }
                })
        };

        let mut progress = 0.0;
        let mut blocked: HashSet<u64> = HashSet::new();
        while !core.ledger.bankrupt {
            let now_gate = if is_magnifier {
                Some(core.event_ns)
            } else {
                None
            };
            // Causally seed/update TrailingStop using ONLY the current segment start `cur`
            // (NEVER lookahead `v[leg + 1]` before evaluating crossing!).
            core.venue.update_trailing_at_point(
                |s| active_set.contains(&s),
                |o| {
                    let p_arr = match o.trigger_basis {
                        TriggerBasis::Mark => mark_path.unwrap_or(last_path),
                        TriggerBasis::Index => index_path.unwrap_or(last_path),
                        TriggerBasis::Last => last_path,
                    };
                    let v = p_arr[o.symbol_idx];
                    v[leg] + progress * (v[leg + 1] - v[leg])
                },
                now_gate,
            );

            // Any non-rested Limit (e.g., skipped by volume_cap in match_opening_bar or just
            // converted from StopLimit) that does NOT cross at the current segment start now sits
            // passively on the book (`rested_on_book = true`).
            let mut to_mark_rested: Vec<u64> = Vec::new();
            for o in core.venue.open_orders_slice() {
                if o.order_type != OrderType::Limit || o.rested_on_book {
                    continue;
                }
                let s = o.symbol_idx;
                if !active_set.contains(&s)
                    || blocked.contains(&o.order_id)
                    || !Self::eligible_bar(data, o, bar)
                    || !data.is_valid(bar, s)
                {
                    continue;
                }
                if let Some(now_ns) = now_gate {
                    if o.activate_time_ns > now_ns {
                        continue;
                    }
                }
                let v = last_path[s];
                let start = v[leg] + progress * (v[leg + 1] - v[leg]);
                if Self::crossing_bar(core, data, o, bar, start, start).is_none() {
                    to_mark_rested.push(o.order_id);
                }
            }
            for oid in to_mark_rested {
                core.venue.mark_order_rested(oid);
            }

            let mut best_hit: Option<(f64, bool, u64)> = None;
            for o in core.venue.open_orders_slice() {
                let s = o.symbol_idx;
                let already_filled = if is_magnifier {
                    sub_filled
                        .as_ref()
                        .map_or(false, |sf| sf.contains(&o.order_id))
                } else {
                    o.filled_bar == bar as i64
                };
                if !active_set.contains(&s)
                    || blocked.contains(&o.order_id)
                    || already_filled
                    || !Self::eligible_bar(data, o, bar)
                    || !data.is_valid(bar, s)
                {
                    continue;
                }
                if blocked_by_coarse_tp(o) {
                    continue;
                }
                if let Some(now_ns) = now_gate {
                    if o.activate_time_ns > now_ns {
                        continue;
                    }
                }
                let tb = if o.order_type == OrderType::Limit {
                    TriggerBasis::Last
                } else {
                    o.trigger_basis
                };
                let p_arr = match tb {
                    TriggerBasis::Mark => mark_path.unwrap_or(last_path),
                    TriggerBasis::Index => index_path.unwrap_or(last_path),
                    TriggerBasis::Last => last_path,
                };
                let v = p_arr[s];
                let start = v[leg] + progress * (v[leg + 1] - v[leg]);
                let end_px = v[leg + 1];
                // On a monotonic favorable segment for TrailingStop (Sell rising / Buy falling),
                // the stop cannot trigger past `start` — only evaluate crossing at `start`
                // against the prior trigger_price (ratcheting happens AFTER advancing).
                let eval_end = if o.order_type == OrderType::TrailingStop
                    && ((o.side == OrderSide::Sell && end_px > start)
                        || (o.side == OrderSide::Buy && end_px < start))
                {
                    start
                } else {
                    end_px
                };
                if let Some(delta) = Self::crossing_bar(core, data, o, bar, start, eval_end) {
                    let cand = (delta, !o.reduce_only, o.order_id);
                    let better = match best_hit {
                        None => true,
                        Some(cur) => {
                            cand.0 < cur.0
                                || (cand.0 == cur.0 && (cand.1, cand.2) < (cur.1, cur.2))
                        }
                    };
                    if better {
                        best_hit = Some(cand);
                    }
                }
            }

            let step = best_hit.map_or(1.0, |h| h.0);
            progress += step * (1.0 - progress);
            let next_raw = interpolate_raw(raw, progress);
            let next_marks = interpolate_marks(marks, progress, &next_raw);
            core.event_quotes = next_raw.clone();
            if is_magnifier {
                for &s in active_syms {
                    let px = next_raw[s].last;
                    core.live_last[s] = px;
                    core.live_bids[s] = px;
                    core.live_asks[s] = px;
                }
            }
            if core.check_margin(
                Some(data),
                bar as i64,
                &next_marks,
                &next_raw,
                2,
                Some(marks),
                Some(raw),
            )? {
                return Ok(true);
            }
            *raw = next_raw;
            *marks = next_marks;
            // Now that price has actually reached `progress` (`mid_px` if interrupted, or
            // `v[leg + 1]` if uninterrupted), causally ratchet TrailingStop anchors to the
            // reached price for subsequent sub-segments / legs.
            core.venue.update_trailing_at_point(
                |s| active_set.contains(&s),
                |o| {
                    let p_arr = match o.trigger_basis {
                        TriggerBasis::Mark => mark_path.unwrap_or(last_path),
                        TriggerBasis::Index => index_path.unwrap_or(last_path),
                        TriggerBasis::Last => last_path,
                    };
                    let v = p_arr[o.symbol_idx];
                    v[leg] + progress * (v[leg + 1] - v[leg])
                },
                now_gate,
            );
            for &idx in &core.ledger.active_indices {
                let s = core.ledger.positions[idx].symbol_idx;
                if !is_magnifier || active_set.contains(&s) {
                    PortfolioLedger::update_excursion(&mut core.ledger.positions[idx], raw[s].last);
                }
            }

            let Some((hit_delta, _, hit_oid)) = best_hit else {
                break;
            };
            let Some(hit_ord) = core.venue.find_open_order(hit_oid).cloned() else {
                break;
            };
            if !is_magnifier && hit_ord.order_type == OrderType::StopMarket {
                let s = hit_ord.symbol_idx;
                let mut tp_also = false;
                for other in core.venue.open_orders_slice() {
                    if other.symbol_idx != s
                        || other.order_type != OrderType::TakeProfit
                        || !Self::eligible_bar(data, other, bar)
                        || blocked_by_coarse_tp(other)
                    {
                        continue;
                    }
                    let p_arr = match other.trigger_basis {
                        TriggerBasis::Mark => mark_path.unwrap_or(last_path),
                        TriggerBasis::Index => index_path.unwrap_or(last_path),
                        TriggerBasis::Last => last_path,
                    };
                    if p_arr[s][(leg + 1)..]
                        .iter()
                        .any(|&x| Self::crossing_bar(core, data, other, bar, x, x).is_some())
                    {
                        tp_also = true;
                        break;
                    }
                }
                if tp_also {
                    core.venue.assumptions.stop_first += 1;
                }
            }
            // For passive resting Limits crossing intraday (`hit_delta > 0.0`), subsequent legs (`leg > 0`),
            // or slipped marketable limits returned to the book (`requires_trade_through`), fill at
            // `order.limit_price`, never giving free improvement to a bar extreme!
            let fill_px = if hit_ord.order_type == OrderType::Limit
                && hit_ord.rested_on_book
                && (hit_delta > 0.0 || leg > 0 || hit_ord.requires_trade_through)
            {
                maker_base_price_for_limit(
                    &core.ledger.specs[hit_ord.symbol_idx],
                    hit_ord.side,
                    hit_ord.limit_price,
                    core.config.cost_multiple,
                )
            } else {
                raw[hit_ord.symbol_idx].last
            };
            let was_stop_limit = hit_ord.order_type == OrderType::StopLimit;
            let was_rested = hit_ord.rested_on_book;
            if Self::match_bar_order(core, data, hit_oid, bar, fill_px, 2)? {
                if !was_stop_limit {
                    if let Some(sf) = sub_filled.as_deref_mut() {
                        sf.insert(hit_oid);
                    }
                }
            } else {
                let transitioned_to_trade_through = hit_ord.order_type == OrderType::Limit
                    && !was_rested
                    && core
                        .venue
                        .find_open_order(hit_oid)
                        .is_some_and(|o| o.rested_on_book && o.requires_trade_through);
                if !transitioned_to_trade_through {
                    blocked.insert(hit_oid);
                }
            }
        }
        Ok(false)
    }

    /// Match all eligible open orders against a single live quote `(bid, ask)` or trade `(price, size)`.
    #[allow(clippy::too_many_arguments)]
    pub fn match_price_point(
        core: &mut SimulationCore,
        data: Option<&BarMatrixData>,
        bar_idx: i64,
        sym_idx: usize,
        bid: f64,
        ask: f64,
        is_real_quote: bool,
        trade_vol: Option<f64>,
    ) -> Result<(), String> {
        Self::match_price_point_filtered(
            core,
            data,
            bar_idx,
            sym_idx,
            bid,
            ask,
            is_real_quote,
            trade_vol,
            None,
        )
    }

    /// Match open orders at a single live price point, optionally restricted to trigger orders
    /// using a specific `TriggerBasis` (used when auxiliary Mark / Index price events arrive).
    #[allow(clippy::too_many_arguments)]
    pub fn match_price_point_filtered(
        core: &mut SimulationCore,
        data: Option<&BarMatrixData>,
        bar_idx: i64,
        sym_idx: usize,
        bid: f64,
        ask: f64,
        is_real_quote: bool,
        trade_vol: Option<f64>,
        basis_filter: Option<TriggerBasis>,
    ) -> Result<(), String> {
        if !core.venue.has_open_book() || core.ledger.bankrupt {
            return Ok(());
        }
        if !(bid.is_finite() && bid > 0.0 && ask.is_finite() && ask > 0.0) {
            return Ok(());
        }
        let now_ns = core.event_ns;

        // 1. Update trailing stops on this symbol (100% of ticks & mark/index updates!)
        core.venue.update_trailing_for_symbol(
            sym_idx,
            now_ns,
            bid,
            ask,
            core.live_mark[sym_idx],
            core.live_index[sym_idx],
            basis_filter,
        );

        // 2. Collect candidate orders sorted by (!reduce_only, order_id)
        let order_ids = core.venue.collect_open_order_ids_sorted(|o| {
            if o.symbol_idx != sym_idx || o.activate_time_ns > now_ns {
                return false;
            }
            if let Some(bf) = basis_filter {
                o.trigger_basis == bf
                    && !matches!(o.order_type, OrderType::Market | OrderType::Limit)
            } else {
                true
            }
        });
        if order_ids.is_empty() {
            return Ok(());
        }

        for (_, oid) in order_ids {
            if core.ledger.bankrupt {
                break;
            }
            let Some(ord) = core.venue.find_open_order(oid).cloned() else {
                continue;
            };
            let exec_side_px = match ord.side {
                OrderSide::Buy => ask,
                OrderSide::Sell => bid,
            };
            if ord.trigger_basis != TriggerBasis::Last {
                core.maybe_warn_tick_mark_index_trigger(sym_idx, ord.trigger_basis);
            }
            let trig_ref_px = match ord.trigger_basis {
                TriggerBasis::Mark
                    if core.live_mark[sym_idx].is_finite() && core.live_mark[sym_idx] > 0.0 =>
                {
                    core.live_mark[sym_idx]
                }
                TriggerBasis::Index
                    if core.live_index[sym_idx].is_finite() && core.live_index[sym_idx] > 0.0 =>
                {
                    core.live_index[sym_idx]
                }
                _ => exec_side_px,
            };

            match ord.order_type {
                OrderType::Market => {
                    core.try_fill_order(
                        data,
                        oid,
                        bar_idx,
                        exec_side_px,
                        2,
                        false,
                        false,
                        is_real_quote,
                        trade_vol,
                    )?;
                }
                OrderType::Limit => {
                    let spec = &core.ledger.specs[sym_idx];
                    let eff_maker_px = if is_real_quote {
                        exec_side_px
                    } else {
                        execution_price(
                            spec,
                            ord.side,
                            exec_side_px,
                            ord.remaining_qty(),
                            0.0,
                            0.0,
                            true,
                            core.config.cost_multiple,
                            false,
                        )
                        .0
                    };
                    if !ord.rested_on_book {
                        // Marketable / aggressive limit check on arrival, pre-first-quote admission,
                        // or conversion from StopLimit: crossing executes as TAKER (or rejects if post_only).
                        let ctol = rel_tol(ord.limit_price.max(eff_maker_px).max(1e-15));
                        let crosses = match ord.side {
                            OrderSide::Buy => eff_maker_px <= ord.limit_price + ctol,
                            OrderSide::Sell => eff_maker_px >= ord.limit_price - ctol,
                        };
                        if crosses {
                            if ord.post_only {
                                if let Some(rej) = core.venue.reject_order_now(
                                    oid,
                                    "post_only_would_cross",
                                    core.config.lightweight,
                                ) {
                                    core.push_venue_event(VenueEvent::OrderRejected(rej));
                                }
                                continue;
                            }
                            core.try_fill_order(
                                data,
                                oid,
                                bar_idx,
                                exec_side_px,
                                2,
                                false,
                                true,
                                is_real_quote,
                                trade_vol,
                            )?;
                            // If IOC, expire any unfilled remainder immediately.
                            // Otherwise, do NOT flip `rested_on_book = true` while the order STILL
                            // crosses the live market — only mark rested once it sits passively!
                            if core.venue.find_open_order(oid).is_some()
                                && ord.tif == TimeInForce::Ioc
                            {
                                if let Some(exp) = core.venue.expire_order_now(
                                    oid,
                                    "ioc_expired",
                                    core.config.lightweight,
                                ) {
                                    core.push_venue_event(VenueEvent::OrderStatusLegacy(exp));
                                }
                            }
                        } else if ord.tif == TimeInForce::Ioc {
                            if let Some(exp) = core.venue.expire_order_now(
                                oid,
                                "ioc_expired",
                                core.config.lightweight,
                            ) {
                                core.push_venue_event(VenueEvent::OrderStatusLegacy(exp));
                            }
                        } else {
                            core.venue.mark_order_rested(oid);
                        }
                    } else {
                        // Passive resting limit order on the book: honor `limit_through_ticks`
                        // (or >= 1 tick past breach anchor for slipped marketable limits returned
                        // to the book) and fill as MAKER.
                        let (eff_through_ticks, anchor_px) = if ord.requires_trade_through {
                            let anchor = if ord.trade_through_ref_px > 0.0 {
                                match ord.side {
                                    OrderSide::Buy => ord.limit_price.min(ord.trade_through_ref_px),
                                    OrderSide::Sell => {
                                        ord.limit_price.max(ord.trade_through_ref_px)
                                    }
                                }
                            } else {
                                ord.limit_price
                            };
                            (spec.limit_through_ticks.max(1), anchor)
                        } else {
                            (spec.limit_through_ticks.max(0), ord.limit_price)
                        };
                        let eff_limit = if eff_through_ticks > 0 {
                            let day_ord = (now_ns.div_euclid(DAY_NS) + 719_163) as i32;
                            let tk = tick_size(spec, anchor_px, day_ord);
                            anchor_px - ord.side.sign() * (eff_through_ticks as f64) * tk
                        } else {
                            anchor_px
                        };
                        let htol = rel_tol(eff_limit.max(eff_maker_px).max(1e-15));
                        let hit = match ord.side {
                            OrderSide::Buy => eff_maker_px <= eff_limit + htol,
                            OrderSide::Sell => eff_maker_px >= eff_limit - htol,
                        };
                        if hit {
                            // Passive resting limit orders strictly fill at their own posted limit price
                            // (`limit_base_px`), never capturing free gap improvement across jumped ticks.
                            let limit_base_px = if is_real_quote {
                                ord.limit_price
                            } else {
                                maker_base_price_for_limit(
                                    spec,
                                    ord.side,
                                    ord.limit_price,
                                    core.config.cost_multiple,
                                )
                            };
                            let fill_px = limit_base_px;
                            core.try_fill_order(
                                data,
                                oid,
                                bar_idx,
                                fill_px,
                                2,
                                true,
                                true,
                                is_real_quote,
                                trade_vol,
                            )?;
                            if core.venue.find_open_order(oid).is_some()
                                && ord.tif == TimeInForce::Ioc
                            {
                                if let Some(exp) = core.venue.expire_order_now(
                                    oid,
                                    "ioc_expired",
                                    core.config.lightweight,
                                ) {
                                    core.push_venue_event(VenueEvent::OrderStatusLegacy(exp));
                                }
                            }
                        } else if ord.tif == TimeInForce::Ioc {
                            if let Some(exp) = core.venue.expire_order_now(
                                oid,
                                "ioc_expired",
                                core.config.lightweight,
                            ) {
                                core.push_venue_event(VenueEvent::OrderStatusLegacy(exp));
                            }
                        }
                    }
                }
                OrderType::StopMarket | OrderType::TrailingStop => {
                    if ord.trigger_price <= 0.0 {
                        continue;
                    }
                    let ttol = rel_tol(ord.trigger_price.max(trig_ref_px).max(1e-15));
                    let triggered = match ord.side {
                        OrderSide::Buy => trig_ref_px >= ord.trigger_price - ttol,
                        OrderSide::Sell => trig_ref_px <= ord.trigger_price + ttol,
                    };
                    if triggered {
                        core.try_fill_order(
                            data,
                            oid,
                            bar_idx,
                            exec_side_px,
                            2,
                            false,
                            true,
                            is_real_quote,
                            trade_vol,
                        )?;
                    }
                }
                OrderType::TakeProfit => {
                    let ttol = rel_tol(ord.trigger_price.max(trig_ref_px).max(1e-15));
                    let triggered = match ord.side {
                        OrderSide::Buy => trig_ref_px <= ord.trigger_price + ttol,
                        OrderSide::Sell => trig_ref_px >= ord.trigger_price - ttol,
                    };
                    if triggered {
                        core.try_fill_order(
                            data,
                            oid,
                            bar_idx,
                            exec_side_px,
                            2,
                            true,
                            true,
                            is_real_quote,
                            trade_vol,
                        )?;
                    }
                }
                OrderType::StopLimit => {
                    let ttol = rel_tol(ord.trigger_price.max(trig_ref_px).max(1e-15));
                    let triggered = match ord.side {
                        OrderSide::Buy => trig_ref_px >= ord.trigger_price - ttol,
                        OrderSide::Sell => trig_ref_px <= ord.trigger_price + ttol,
                    };
                    if triggered {
                        core.venue
                            .convert_stop_limit_to_limit(oid, core.config.lightweight);
                        let eff_maker_px = if is_real_quote {
                            exec_side_px
                        } else {
                            execution_price(
                                &core.ledger.specs[sym_idx],
                                ord.side,
                                exec_side_px,
                                ord.remaining_qty(),
                                0.0,
                                0.0,
                                true,
                                core.config.cost_multiple,
                                false,
                            )
                            .0
                        };
                        let ctol = rel_tol(ord.limit_price.max(eff_maker_px).max(1e-15));
                        let crosses = match ord.side {
                            OrderSide::Buy => eff_maker_px <= ord.limit_price + ctol,
                            OrderSide::Sell => eff_maker_px >= ord.limit_price - ctol,
                        };
                        if crosses {
                            if ord.post_only {
                                if let Some(rej) = core.venue.reject_order_now(
                                    oid,
                                    "post_only_would_cross",
                                    core.config.lightweight,
                                ) {
                                    core.push_venue_event(VenueEvent::OrderRejected(rej));
                                }
                                continue;
                            }
                            core.try_fill_order(
                                data,
                                oid,
                                bar_idx,
                                exec_side_px,
                                2,
                                false,
                                true,
                                is_real_quote,
                                trade_vol,
                            )?;
                            if core.venue.find_open_order(oid).is_some()
                                && ord.tif == TimeInForce::Ioc
                            {
                                if let Some(exp) = core.venue.expire_order_now(
                                    oid,
                                    "ioc_expired",
                                    core.config.lightweight,
                                ) {
                                    core.push_venue_event(VenueEvent::OrderStatusLegacy(exp));
                                }
                            }
                        } else if ord.tif == TimeInForce::Ioc {
                            if let Some(exp) = core.venue.expire_order_now(
                                oid,
                                "ioc_expired",
                                core.config.lightweight,
                            ) {
                                core.push_venue_event(VenueEvent::OrderStatusLegacy(exp));
                            }
                        } else {
                            core.venue.mark_order_rested(oid);
                        }
                    }
                }
            }
        }
        core.flush_terminal_orders_to_sink()
    }
}
