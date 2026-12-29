//! Fee/tax computation, affordability & margin sizing, unified order fill execution
//! (`try_fill_order` split into clear stages), cross-ticket reduction, and bracket child spawning.
use crate::bar_data::BarMatrixData;
use crate::engine::{CallbackDispatch, SimulationCore};
use crate::rules::{
    can_fill_bar, commission_and_tax_with_fx, execution_price, is_t_plus_1, rel_tol, round_qty,
    safe_floor_steps, snap_grid_value, tax_rounding,
};
use crate::types::{
    CapitalModel, FillRs, InstrumentSpecRs, OrderRequest, OrderRs, OrderSide, OrderType,
    PositionMode, PositionSide, TimeInForce, DAY_NS,
};
use crate::venue::VenueEvent;

struct FillPositionSnapshot {
    pos_qty: f64,
    pos_sellable: f64,
    pos_locked: f64,
    pos_last_px: f64,
    cross_ticket_reduce: bool,
}

impl SimulationCore {
    // ── Fees with per-order per-day contract note (HK 1 HKD ceil stamp duty) ──

    #[allow(clippy::too_many_arguments)]
    fn preview_fees(
        &self,
        order_id: u64,
        sym_idx: usize,
        side: OrderSide,
        qty: f64,
        price: f64,
        day_ord: i32,
        is_maker: bool,
    ) -> (f64, f64, f64, f64) {
        let spec = &self.ledger.specs[sym_idx];
        let multiple = self.config.cost_multiple;
        let fx = self.fx_cache[sym_idx];
        let tax_fx = self.tax_fx_cache[sym_idx];
        let tax_fx_ratio = if fx.is_finite() && fx > 0.0 && tax_fx.is_finite() && tax_fx > 0.0 {
            fx / tax_fx
        } else {
            1.0
        };
        let (fee, mut cum_tax) = commission_and_tax_with_fx(
            spec, side, qty, price, day_ord, is_maker, multiple, fx, tax_fx,
        );
        let mut tax_value = price * qty * spec.contract_multiplier * tax_fx_ratio;
        let mut prior = 0.0;
        if tax_rounding(spec, day_ord).is_some() {
            if let Some(&(prev_day, prev_tax_val, prev_tax)) = self.venue.tax_notes.get(&order_id) {
                if prev_day == day_ord {
                    tax_value += prev_tax_val;
                    prior = prev_tax;
                    let (_, ct) = commission_and_tax_with_fx(
                        spec,
                        side,
                        1.0,
                        tax_value / spec.contract_multiplier,
                        day_ord,
                        is_maker,
                        multiple,
                        1.0,
                        1.0,
                    );
                    cum_tax = ct;
                }
            }
        }
        (fee, cum_tax - prior, tax_value, cum_tax)
    }

    #[allow(clippy::too_many_arguments)]
    pub(super) fn compute_fees(
        &mut self,
        order_id: u64,
        sym_idx: usize,
        side: OrderSide,
        qty: f64,
        price: f64,
        day_ord: i32,
        is_maker: bool,
        commit: bool,
    ) -> (f64, f64) {
        let (fee, tax, value, cum_tax) =
            self.preview_fees(order_id, sym_idx, side, qty, price, day_ord, is_maker);
        if commit && tax_rounding(&self.ledger.specs[sym_idx], day_ord).is_some() {
            self.venue
                .tax_notes
                .insert(order_id, (day_ord, value, cum_tax));
        }
        (fee, tax)
    }

    // ── Affordability & Margin Check ──────────────────────────────────────────

    /// Binary search the largest valid grid quantity `min_q + k * step` in `[lo_qty, hi_qty]`
    /// satisfying `pred(q)`. Assumes `pred` is monotonically non-increasing on `[lo_qty, hi_qty]`.
    fn search_max_affordable_qty(
        spec: &InstrumentSpecRs,
        pos_qty: f64,
        side: OrderSide,
        lo_qty: f64,
        hi_qty: f64,
        pred: impl Fn(f64) -> bool,
    ) -> f64 {
        let (hi_rnd, _) = round_qty(spec, hi_qty, false, pos_qty, side);
        if hi_rnd <= 0.0 {
            return 0.0;
        }
        if pred(hi_rnd) {
            return hi_rnd;
        }
        let min_q = if spec.min_qty > 0.0 {
            spec.min_qty
        } else {
            1.0
        };
        let step = if spec.qty_step > 0.0 {
            spec.qty_step
        } else {
            min_q
        };
        if step > 0.0 {
            let hi_steps =
                safe_floor_steps((hi_rnd - min_q) / step, hi_rnd / step).max(0.0) as u64;
            let lo_steps = if lo_qty > min_q + rel_tol(min_q) {
                safe_floor_steps((lo_qty - min_q) / step, lo_qty / step).max(0.0) as u64
            } else {
                0
            };
            let mut best = 0.0_f64;
            if lo_steps <= hi_steps {
                let mut lo = lo_steps;
                let mut hi = hi_steps;
                while lo <= hi {
                    let mid = lo + (hi - lo) / 2;
                    let q_try = snap_grid_value(min_q, mid as f64, step);
                    let (q_rnd, _) = round_qty(spec, q_try, false, pos_qty, side);
                    if q_rnd > 0.0 && pred(q_rnd) {
                        best = q_rnd;
                        lo = mid + 1;
                    } else {
                        if mid == lo_steps {
                            break;
                        }
                        hi = mid - 1;
                    }
                }
            }
            best
        } else {
            let mut lo = lo_qty.max(0.0);
            let mut hi = hi_rnd;
            for _ in 0..48 {
                let mid = 0.5 * (lo + hi);
                if mid > 0.0 && pred(mid) {
                    lo = mid;
                } else {
                    hi = mid;
                }
            }
            let (q_rnd, _) = round_qty(spec, lo, false, pos_qty, side);
            if q_rnd > 0.0 && pred(q_rnd) {
                q_rnd
            } else {
                0.0
            }
        }
    }

    #[allow(clippy::too_many_arguments)]
    fn check_affordability(
        &self,
        data: Option<&BarMatrixData>,
        order_id: u64,
        sym_idx: usize,
        pos_qty: f64,
        pos_locked_short: f64,
        _pos_last_valid_px: f64,
        side: OrderSide,
        increasing_qty: f64,
        exec_px: f64,
        _est_cost_base: f64,
        bar_idx: i64,
        closing_qty: f64,
        day_ord: i32,
        is_maker: bool,
    ) -> (bool, f64, Option<&'static str>) {
        let spec = &self.ledger.specs[sym_idx];
        let cm = self.ledger.capital_models[sym_idx];
        let mult = spec.contract_multiplier;
        let fx = self.fx_cache[sym_idx];
        let tax_fx = self.tax_fx_cache[sym_idx];

        let fee_and_tax_base = |cand_inc: f64| -> f64 {
            let (f, tx, _, _) = self.preview_fees(
                order_id,
                sym_idx,
                side,
                closing_qty + cand_inc,
                exec_px,
                day_ord,
                is_maker,
            );
            f * fx + tx * tax_fx
        };

        if cm == CapitalModel::Cash {
            if side == OrderSide::Sell {
                return (true, increasing_qty, None);
            }
            let cash = self.ledger.cash;
            let total_cost_for = |cand_inc: f64| -> f64 {
                cand_inc * mult * exec_px * fx + fee_and_tax_base(cand_inc)
            };
            if total_cost_for(increasing_qty) <= cash + 1e-9 {
                return (true, increasing_qty, None);
            }
            if cash <= 0.0 {
                return (false, 0.0, Some("insufficient_cash"));
            }
            let unit = mult * exec_px * fx;
            let raw_hi = if unit > 0.0 {
                (cash / unit).min(increasing_qty).max(0.0)
            } else {
                0.0
            };
            let rounded = Self::search_max_affordable_qty(spec, pos_qty, side, 0.0, raw_hi, |q| {
                total_cost_for(q) <= cash + 1e-9
            });
            if rounded <= 0.0 {
                return (false, 0.0, Some("insufficient_cash"));
            }
            return (true, rounded, Some("insufficient_cash"));
        }

        // Margin Wallet or Stock Margin: compute TRUE incremental portfolio initial margin
        // using `PortfolioLedger::symbol_initial_margin` (honoring DUAL_SIDE largest-leg and
        // TICKET `cfd_margin_hedged`), plus exact fees & buy-side stamp duty!
        let eq = self.ledger.equity_at(&self.event_quotes, &self.fx_cache);
        if eq <= 0.0 {
            return (false, 0.0, Some("insufficient_margin"));
        }
        let used_im = self.ledger.initial_margin_at(
            &self.event_quotes,
            &self.fx_cache,
            &self.margin_fx_cache,
        );
        let (cur_l, cur_l_px, cur_s, cur_s_px) =
            self.ledger.symbol_leg_totals(sym_idx, &self.event_quotes);
        let cur_sym_im = self.ledger.symbol_initial_margin(
            sym_idx,
            cur_l,
            cur_l_px,
            cur_s,
            cur_s_px,
            fx,
            self.margin_fx_cache[sym_idx],
        );
        let other_syms_im = (used_im - cur_sym_im).max(0.0);
        let mfx_exec = self.margin_fx_rate_at(data, bar_idx, sym_idx, exec_px);

        let closed_l = if closing_qty > 0.0 && pos_qty > 0.0 {
            closing_qty.min(cur_l)
        } else {
            0.0
        };
        let closed_s = if closing_qty > 0.0 && pos_qty < 0.0 {
            closing_qty.min(cur_s)
        } else {
            0.0
        };
        let rem_l = (cur_l - closed_l).max(0.0);
        let rem_s = (cur_s - closed_s).max(0.0);

        let post_total_im_for = |cand_inc: f64| -> f64 {
            let (new_l, new_l_px, new_s, new_s_px) = if side == OrderSide::Buy {
                let nl = rem_l + cand_inc;
                let npx = if nl > 0.0 {
                    if rem_l > 0.0 && cur_l_px > 0.0 {
                        (rem_l * cur_l_px + cand_inc * exec_px) / nl
                    } else {
                        exec_px
                    }
                } else {
                    0.0
                };
                (nl, npx, rem_s, cur_s_px)
            } else {
                let ns = rem_s + cand_inc;
                let npx = if ns > 0.0 {
                    if rem_s > 0.0 && cur_s_px > 0.0 {
                        (rem_s * cur_s_px + cand_inc * exec_px) / ns
                    } else {
                        exec_px
                    }
                } else {
                    0.0
                };
                (rem_l, cur_l_px, ns, npx)
            };
            let new_sym_im = self.ledger.symbol_initial_margin(
                sym_idx,
                new_l,
                new_l_px,
                new_s,
                new_s_px,
                fx,
                mfx_exec,
            );
            other_syms_im + new_sym_im
        };

        let lev = spec.leverage.max(1.0);
        let enforce_1x_cash = cm == CapitalModel::StockMargin && side == OrderSide::Buy && lev <= 1.0;
        let mut post_close_cash = f64::INFINITY;
        if enforce_1x_cash {
            let mut pc = self.ledger.cash;
            if closing_qty > 0.0 && pos_qty < 0.0 {
                let frac = (closing_qty / pos_qty.abs()).min(1.0);
                pc += pos_locked_short * frac - closing_qty * mult * exec_px * fx;
            }
            if pc <= 0.0 {
                return (
                    false,
                    0.0,
                    Some("insufficient_free_cash_short_proceeds_locked"),
                );
            }
            post_close_cash = pc;
        }

        let is_affordable = |cand_inc: f64| -> bool {
            let cost_base = fee_and_tax_base(cand_inc);
            if post_total_im_for(cand_inc) + cost_base > eq + 1e-6 {
                return false;
            }
            if enforce_1x_cash
                && cand_inc * mult * exec_px * fx + cost_base > post_close_cash + 1e-9
            {
                return false;
            }
            true
        };

        if is_affordable(increasing_qty) {
            return (true, increasing_qty, None);
        }

        // For hedged modes (DUAL_SIDE / TICKET), IM decreases/stays flat while hedging up to
        // `opp_qty` and increases beyond `opp_qty`. Anchor binary search lower bound at `hedge_pivot`
        // if affordable so margin-reducing hedges are never rejected even when `used_im` is high.
        let opp_qty = if self.ledger.position_mode != PositionMode::Net
            && !self.ledger.hedged_margin_gross
        {
            if side == OrderSide::Buy { rem_s } else { rem_l }
        } else {
            0.0
        };
        let hedge_pivot = opp_qty.min(increasing_qty);
        let search_lo = if hedge_pivot > 0.0 && is_affordable(hedge_pivot) {
            hedge_pivot
        } else {
            0.0
        };

        let rounded = Self::search_max_affordable_qty(
            spec,
            pos_qty,
            side,
            search_lo,
            increasing_qty,
            is_affordable,
        );
        if rounded <= 0.0 {
            return (false, 0.0, Some("insufficient_margin"));
        }
        (true, rounded, Some("insufficient_margin"))
    }

    // ── Unified Fill Execution Stages (Bar & Tick modes) ──────────────────────

    fn resolve_fill_position_snapshot(&self, order: &OrderRs) -> FillPositionSnapshot {
        let s = order.symbol_idx;
        let cross_ticket_reduce = self.ledger.position_mode == PositionMode::Ticket
            && order.reduce_only
            && order.position_id == 0;
        if cross_ticket_reduce {
            let opp_qty = self
                .ledger
                .total_opposite_ticket_qty(s, order.side, order.position_side);
            let signed_pos = if opp_qty > 0.0 {
                if order.side == OrderSide::Sell {
                    opp_qty
                } else {
                    -opp_qty
                }
            } else {
                0.0
            };
            let opp_sellable = self
                .ledger
                .total_opposite_ticket_sellable(s, order.side, order.position_side);
            let last_px = self
                .ledger
                .resolve_position_index_for_order(s, order.side, order.position_side, 0, true)
                .map_or(0.0, |idx| self.ledger.positions[idx].last_valid_price);
            FillPositionSnapshot {
                pos_qty: signed_pos,
                pos_sellable: opp_sellable,
                pos_locked: 0.0,
                pos_last_px: last_px,
                cross_ticket_reduce,
            }
        } else if let Some(pidx) = self.ledger.resolve_position_index_for_order(
            s,
            order.side,
            order.position_side,
            order.position_id,
            order.reduce_only,
        ) {
            let p = &self.ledger.positions[pidx];
            FillPositionSnapshot {
                pos_qty: p.qty,
                pos_sellable: p.sellable_qty,
                pos_locked: p.locked_short_proceeds,
                pos_last_px: p.last_valid_price,
                cross_ticket_reduce,
            }
        } else {
            FillPositionSnapshot {
                pos_qty: 0.0,
                pos_sellable: 0.0,
                pos_locked: 0.0,
                pos_last_px: 0.0,
                cross_ticket_reduce,
            }
        }
    }

    fn reject_or_keep_open(
        &mut self,
        order_id: u64,
        reason: &str,
        keep_open_on_block: bool,
    ) -> Result<(), String> {
        if keep_open_on_block {
            return Ok(());
        }
        if let Some(rej) = self
            .venue
            .reject_order_now(order_id, reason, self.config.lightweight)
        {
            self.push_order_rejected_cb(rej);
            self.flush_terminal_orders_to_sink()?;
        }
        Ok(())
    }

    /// Stage 1 of `try_fill_order`: membership, delisting, reduce-only / slot-sign clamping,
    /// T+1 sellable_qty gate, bar-level `can_fill_bar`, and volume participation cap.
    /// Returns `Ok(true)` if the order may proceed to pricing & affordability, `Ok(false)` if blocked/rejected.
    #[allow(clippy::too_many_arguments)]
    fn apply_pre_fill_gates(
        &mut self,
        data: Option<&BarMatrixData>,
        order: &mut OrderRs,
        spec: &InstrumentSpecRs,
        snap: &FillPositionSnapshot,
        bar_idx: i64,
        base_price: f64,
        phase: u8,
        keep_open_on_block: bool,
        trade_tick_vol: Option<f64>,
        qty: &mut f64,
    ) -> Result<bool, String> {
        let order_id = order.order_id;
        let s = order.symbol_idx;
        let pos_qty = snap.pos_qty;

        // Membership gate
        if let Some(d) = data {
            if d.membership.is_some()
                && !order.is_liquidation
                && !order.is_delisting_exit
                && !d.is_member(self.visible_bar, s)
            {
                if pos_qty * order.side.sign() >= 0.0 {
                    self.reject_or_keep_open(order_id, "outside_universe", false)?;
                    return Ok(false);
                }
                order.reduce_only = true;
                self.venue.set_order_reduce_only(order_id, true);
            }
        }

        // Delisting gate
        if let Some(dl_ns) = spec.delisted_at_ns {
            if self.event_ns >= dl_ns && !order.is_delisting_exit {
                self.reject_or_keep_open(order_id, "delisted", false)?;
                return Ok(false);
            }
        }

        // Reduce-only clamping & DUAL_SIDE/TICKET slot-sign protection
        if order.reduce_only {
            if pos_qty == 0.0 {
                if let Some(c) = self.venue.cancel_order_now(
                    order_id,
                    "reduce_only_no_position",
                    self.config.lightweight,
                ) {
                    self.push_venue_event(VenueEvent::OrderCancelled(c));
                    self.flush_terminal_orders_to_sink()?;
                }
                return Ok(false);
            }
            if (pos_qty > 0.0 && order.side != OrderSide::Sell)
                || (pos_qty < 0.0 && order.side != OrderSide::Buy)
            {
                if let Some(c) = self.venue.cancel_order_now(
                    order_id,
                    "reduce_only_wrong_side",
                    self.config.lightweight,
                ) {
                    self.push_venue_event(VenueEvent::OrderCancelled(c));
                    self.flush_terminal_orders_to_sink()?;
                }
                return Ok(false);
            }
            if *qty > pos_qty.abs() {
                *qty = pos_qty.abs();
            }
        } else if self.ledger.position_mode == PositionMode::DualSide {
            // In DUAL_SIDE, Sell targeting Long slot or Buy targeting Short slot can ONLY reduce
            // that slot and must NEVER invert the slot's sign!
            let is_slot_closing = (order.position_side == PositionSide::Long
                && order.side == OrderSide::Sell)
                || (order.position_side == PositionSide::Short && order.side == OrderSide::Buy);
            if is_slot_closing {
                if pos_qty == 0.0 {
                    self.reject_or_keep_open(order_id, "slot_sign_violation", false)?;
                    return Ok(false);
                }
                if *qty > pos_qty.abs() {
                    *qty = pos_qty.abs();
                }
            }
        } else if self.ledger.position_mode == PositionMode::Ticket && order.position_id > 0 {
            // In TICKET mode, an explicit position_id must target a live ticket and must NEVER
            // invert that ticket's sign!
            let target_side = self
                .ledger
                .positions
                .iter()
                .find(|p| p.position_id == order.position_id && p.qty != 0.0)
                .map(|p| p.position_side);
            let Some(tside) = target_side else {
                self.reject_or_keep_open(order_id, "invalid_position_id", false)?;
                return Ok(false);
            };
            let is_ticket_closing = (tside == PositionSide::Long && order.side == OrderSide::Sell)
                || (tside == PositionSide::Short && order.side == OrderSide::Buy);
            if is_ticket_closing && *qty > pos_qty.abs() {
                *qty = pos_qty.abs();
            }
        }

        // T+1 sellable_qty gate
        if order.side == OrderSide::Sell
            && pos_qty > 0.0
            && !order.is_delisting_exit
            && !order.is_liquidation
        {
            let t1 = is_t_plus_1(spec);
            let sellable = if t1 {
                if self.config.shorting_allowed && pos_qty <= 0.0 {
                    f64::INFINITY
                } else if self.config.shorting_allowed && pos_qty > 0.0 && !order.reduce_only {
                    if snap.pos_sellable < pos_qty {
                        snap.pos_sellable.max(0.0)
                    } else {
                        f64::INFINITY
                    }
                } else {
                    snap.pos_sellable.max(0.0)
                }
            } else if order.reduce_only {
                pos_qty
            } else {
                f64::INFINITY
            };
            if sellable <= rel_tol(pos_qty.abs()) {
                if keep_open_on_block {
                    if !self.config.lightweight {
                        let lbl = if order.tag.is_empty() {
                            order.order_type.label().to_string()
                        } else {
                            order.tag.clone()
                        };
                        self.pending_callbacks.push(CallbackDispatch::Log {
                            ts_ms: self.event_ns / 1_000_000,
                            kind: "Not filled".to_string(),
                            instrument: Some(spec.symbol.clone()),
                            text: format!(
                                "Order #{} ({lbl}) blocked: t_plus_1_locked",
                                order.order_id
                            ),
                        });
                    }
                    if self.hooks.on_order_rejected {
                        let mut rej_view = order.clone();
                        rej_view.reason = "t_plus_1_locked".to_string();
                        self.venue.set_order_reason(order_id, "t_plus_1_locked");
                        self.pending_callbacks
                            .push(CallbackDispatch::OnOrderRejected(rej_view));
                    }
                    return Ok(false);
                }
                self.reject_or_keep_open(order_id, "t_plus_1_locked", false)?;
                return Ok(false);
            }
            if *qty > sellable && (t1 || order.reduce_only) {
                *qty = sellable;
            }
        }

        // Bar-level can_fill gate (halted, CN limit-up / limit-down)
        if let Some(d) = data {
            if bar_idx >= 0 && (bar_idx as usize) < d.n_bars {
                let b = bar_idx as usize;
                let check = can_fill_bar(
                    spec,
                    order.side,
                    order.is_delisting_exit,
                    d.is_valid(b, s),
                    d.raw_open_at(b, s),
                    d.raw_high_at(b, s),
                    d.raw_low_at(b, s),
                    d.raw_close_at(b, s),
                    d.raw_volume_at(b, s),
                    base_price,
                    d.lower_limit_at(b, s),
                    d.upper_limit_at(b, s),
                    phase,
                );
                if let Err(reason) = check {
                    self.reject_or_keep_open(order_id, reason, keep_open_on_block)?;
                    return Ok(false);
                }
            }
        }

        // Volume participation cap (trade-tick volume, magnifier sub-bar volume, OR bar volume)
        if let Some(cap_pct) = spec.volume_cap_pct {
            if cap_pct > 0.0 && !order.is_liquidation && !order.is_delisting_exit {
                let avail_vol = if let Some(tv) = trade_tick_vol {
                    let eff = if self.last_trade_vol_ts[s] == self.event_ns {
                        self.trade_vol_avail[s]
                    } else if tv.is_finite() && tv > 0.0 {
                        tv
                    } else {
                        0.0
                    };
                    Some(eff)
                } else if let Some(mv) = self.magnifier_vol_avail {
                    Some(if mv.is_finite() && mv > 0.0 { mv } else { 0.0 })
                } else if let Some(d) = data {
                    if bar_idx >= 0 && (bar_idx as usize) < d.n_bars {
                        let v = d.raw_volume_at(bar_idx as usize, s);
                        if !v.is_finite() {
                            return Ok(false);
                        }
                        Some(v)
                    } else {
                        None
                    }
                } else {
                    None
                };
                if let Some(v) = avail_vol {
                    if (trade_tick_vol.is_some() || self.magnifier_vol_avail.is_some())
                        && (!v.is_finite() || v <= 0.0)
                    {
                        self.reject_or_keep_open(order_id, "volume_cap", keep_open_on_block)?;
                        return Ok(false);
                    }
                    if v > 0.0 {
                        let used = if trade_tick_vol.is_some() {
                            if self.last_trade_vol_ts[s] == self.event_ns {
                                self.trade_vol_used[s]
                            } else {
                                0.0
                            }
                        } else if self.magnifier_vol_avail.is_some() {
                            self.magnifier_vol_used
                        } else {
                            *self.venue.volume_used.get(&s).unwrap_or(&0.0)
                        };
                        let max_vol_qty = (v * (cap_pct / 100.0) - used).max(0.0);
                        if *qty > max_vol_qty {
                            let (capped, _) =
                                round_qty(spec, max_vol_qty, false, pos_qty, order.side);
                            if capped <= 0.0 {
                                self.reject_or_keep_open(
                                    order_id,
                                    "volume_cap",
                                    keep_open_on_block,
                                )?;
                                return Ok(false);
                            }
                            *qty = capped;
                        }
                    }
                }
            }
        }

        Ok(true)
    }

    /// Rule A: When an aggressive (`!is_maker`) Limit order's slippage/impact-adjusted `exec_px`
    /// breaches `order.limit_price`, never zero-out slippage for a free fill:
    /// - IOC orders expire immediately (`ioc_expired`).
    /// - Non-IOC orders rest back on the book (`rested_on_book = true`, `requires_trade_through = true`),
    ///   requiring at least 1 tick of trade-through past `min(limit_price, maker_ref_px)` (Buy)
    ///   or `max(limit_price, maker_ref_px)` (Sell) on subsequent matching steps.
    fn handle_taker_limit_breach(
        &mut self,
        order: &OrderRs,
        spec: &InstrumentSpecRs,
        base_price: f64,
        exec_px: f64,
        is_real_quote: bool,
    ) -> Result<bool, String> {
        let ltol = rel_tol(exec_px.max(order.limit_price).max(1e-15));
        if order.order_type == OrderType::Limit
            && order.side.sign() * (exec_px - order.limit_price) > ltol
        {
            if order.tif == TimeInForce::Ioc {
                if let Some(exp) = self.venue.expire_order_now(
                    order.order_id,
                    "ioc_expired",
                    self.config.lightweight,
                ) {
                    self.push_venue_event(VenueEvent::OrderStatusLegacy(exp));
                    self.flush_terminal_orders_to_sink()?;
                }
            } else {
                let maker_ref_px = if is_real_quote {
                    base_price
                } else {
                    execution_price(
                        spec,
                        order.side,
                        base_price,
                        order.remaining_qty(),
                        0.0,
                        0.0,
                        true,
                        self.config.cost_multiple,
                        false,
                    )
                    .0
                };
                self.venue.mark_order_rested_trade_through(
                    order.order_id,
                    maker_ref_px,
                    self.config.lightweight,
                );
            }
            return Ok(true);
        }
        Ok(false)
    }

    /// Stage 2 of `try_fill_order`: apply `max_position` cap and cash/margin affordability check
    /// to the position-increasing slice, re-pricing and re-computing fees if qty was reduced.
    /// Returns `Ok(None)` if the order was blocked/rejected, or `Ok(Some(partial_reason))` to fill.
    #[allow(clippy::too_many_arguments)]
    fn apply_increasing_qty_caps(
        &mut self,
        data: Option<&BarMatrixData>,
        order: &OrderRs,
        spec: &InstrumentSpecRs,
        snap: &FillPositionSnapshot,
        bar_idx: i64,
        base_price: f64,
        imp_vol: f64,
        imp_adv: f64,
        day_ord: i32,
        is_maker: bool,
        keep_open_on_block: bool,
        is_real_quote: bool,
        qty: &mut f64,
        exec_px: &mut f64,
        spread_cost: &mut f64,
        impact_cost: &mut f64,
        fee: &mut f64,
        tax: &mut f64,
    ) -> Result<Option<Option<String>>, String> {
        let order_id = order.order_id;
        let s = order.symbol_idx;
        let pos_qty = snap.pos_qty;
        let fx = self.fx_cache[s];
        let tax_fx = self.tax_fx_cache[s];

        let signed_delta = if order.side == OrderSide::Buy {
            *qty
        } else {
            -*qty
        };
        let pos_qty_tol = rel_tol(pos_qty.abs().max(*qty));
        let (closing_qty, mut increasing_qty) = if self.ledger.position_mode == PositionMode::Ticket
            && !order.reduce_only
            && order.position_id == 0
        {
            (0.0, *qty)
        } else if pos_qty == 0.0 || pos_qty * signed_delta > 0.0 {
            (0.0, *qty)
        } else if *qty <= pos_qty.abs() + pos_qty_tol {
            ((*qty).min(pos_qty.abs()), 0.0)
        } else {
            (pos_qty.abs(), *qty - pos_qty.abs())
        };

        let mut partial_reason: Option<String> = None;
        if increasing_qty > 0.0 && !order.is_liquidation && !order.is_delisting_exit {
            let equity = self.current_equity();
            let held = if self.ledger.position_mode == PositionMode::Net {
                if closing_qty > 0.0 {
                    0.0
                } else {
                    pos_qty.abs()
                }
            } else {
                let gross: f64 = self
                    .ledger
                    .positions
                    .iter()
                    .filter(|p| p.symbol_idx == s && p.qty != 0.0)
                    .map(|p| p.qty.abs())
                    .sum();
                (gross - closing_qty).max(0.0)
            };
            let allowed =
                equity * self.config.max_position / (spec.contract_multiplier * *exec_px * fx)
                    - held;
            if increasing_qty > allowed + rel_tol(increasing_qty.max(allowed.abs())) {
                let (clamped, _) = round_qty(spec, allowed, false, 0.0, order.side);
                increasing_qty = clamped;
                partial_reason = Some("max_position".to_string());
                self.venue.set_order_reason(order_id, "max_position");
                if increasing_qty <= 0.0 && closing_qty <= 0.0 {
                    self.reject_or_keep_open(order_id, "max_position", keep_open_on_block)?;
                    return Ok(None);
                }
                let (f2, t2) = self.compute_fees(
                    order_id,
                    s,
                    order.side,
                    closing_qty + increasing_qty,
                    *exec_px,
                    day_ord,
                    is_maker,
                    false,
                );
                *fee = f2;
                *tax = t2;
            }
            let (ok_aff, mut adj_inc_qty, aff_reason) = self.check_affordability(
                data,
                order_id,
                s,
                pos_qty,
                snap.pos_locked,
                snap.pos_last_px,
                order.side,
                increasing_qty,
                *exec_px,
                *fee * fx + *tax * tax_fx,
                bar_idx,
                closing_qty,
                day_ord,
                is_maker,
            );
            if !ok_aff && closing_qty > 0.0 {
                if let Some(r) = aff_reason {
                    partial_reason = Some(r.to_string());
                    self.venue.set_order_reason(order_id, r);
                }
                adj_inc_qty = 0.0;
            } else if !ok_aff {
                self.reject_or_keep_open(
                    order_id,
                    aff_reason.unwrap_or("insufficient_funds"),
                    keep_open_on_block,
                )?;
                return Ok(None);
            } else if let Some(r) = aff_reason {
                partial_reason = Some(r.to_string());
                self.venue.set_order_reason(order_id, r);
            }
            let adj_total = closing_qty + adj_inc_qty;
            if adj_total < *qty - rel_tol(*qty) {
                *qty = adj_total;
                let (ep2, sc2, ic2) = execution_price(
                    spec,
                    order.side,
                    base_price,
                    *qty,
                    imp_vol,
                    imp_adv,
                    is_maker,
                    self.config.cost_multiple,
                    is_real_quote,
                );
                *exec_px = ep2;
                *spread_cost = sc2;
                *impact_cost = ic2;
                let (f2, t2) = self.compute_fees(
                    order_id, s, order.side, *qty, *exec_px, day_ord, is_maker, false,
                );
                *fee = f2;
                *tax = t2;
            }
        }
        Ok(Some(partial_reason))
    }

    fn record_fill_volume_cap(
        &mut self,
        sym_idx: usize,
        spec: &InstrumentSpecRs,
        qty: f64,
        trade_tick_vol: Option<f64>,
    ) {
        if spec.volume_cap_pct.unwrap_or(0.0) <= 0.0 {
            return;
        }
        if let Some(tv) = trade_tick_vol {
            if self.last_trade_vol_ts[sym_idx] != self.event_ns {
                self.last_trade_vol_ts[sym_idx] = self.event_ns;
                self.trade_vol_avail[sym_idx] = if tv.is_finite() && tv > 0.0 { tv } else { 0.0 };
                self.trade_vol_used[sym_idx] = 0.0;
            }
            self.trade_vol_used[sym_idx] += qty;
        } else {
            if self.magnifier_vol_avail.is_some() {
                self.magnifier_vol_used += qty;
            }
            *self.venue.volume_used.entry(sym_idx).or_insert(0.0) += qty;
        }
    }

    #[allow(clippy::too_many_arguments)]
    pub fn try_fill_order(
        &mut self,
        data: Option<&BarMatrixData>,
        order_id: u64,
        bar_idx: i64,
        base_price: f64,
        phase: u8,
        is_maker: bool,
        keep_open_on_block: bool,
        is_real_quote: bool,
        trade_tick_vol: Option<f64>,
    ) -> Result<bool, String> {
        if self.ledger.bankrupt {
            return Ok(false);
        }
        let Some(mut order) = self.venue.find_active_order(order_id).cloned() else {
            return Ok(false);
        };
        let s = order.symbol_idx;
        let mut qty = order.remaining_qty();
        if qty <= 0.0 {
            return Ok(false);
        }
        let spec = self.ledger.specs[s].clone();
        let snap = self.resolve_fill_position_snapshot(&order);

        if !self.apply_pre_fill_gates(
            data,
            &mut order,
            &spec,
            &snap,
            bar_idx,
            base_price,
            phase,
            keep_open_on_block,
            trade_tick_vol,
            &mut qty,
        )? {
            return Ok(false);
        }

        let (imp_vol, imp_adv) = match data {
            Some(d) if bar_idx >= 0 && (bar_idx as usize) < d.n_bars => (
                d.impact_vol_at(bar_idx as usize, s),
                d.impact_adv_at(bar_idx as usize, s),
            ),
            _ => (0.0, 0.0),
        };

        let (mut exec_px, mut spread_cost, mut impact_cost) = execution_price(
            &spec,
            order.side,
            base_price,
            qty,
            imp_vol,
            imp_adv,
            is_maker,
            self.config.cost_multiple,
            is_real_quote,
        );
        if exec_px <= 0.0 || !exec_px.is_finite() {
            self.reject_or_keep_open(order_id, "invalid_price", false)?;
            return Ok(false);
        }
        if !is_maker
            && self.handle_taker_limit_breach(&order, &spec, base_price, exec_px, is_real_quote)?
        {
            return Ok(false);
        }

        let day_ord = match data {
            Some(d) if bar_idx >= 0 && (bar_idx as usize) < d.n_bars => {
                d.session_id(bar_idx as usize, s)
            }
            _ => (self.event_ns.div_euclid(DAY_NS) + 719_163) as i32,
        };
        let (mut fee, mut tax) =
            self.compute_fees(order_id, s, order.side, qty, exec_px, day_ord, is_maker, false);

        let Some(partial_reason) = self.apply_increasing_qty_caps(
            data,
            &order,
            &spec,
            &snap,
            bar_idx,
            base_price,
            imp_vol,
            imp_adv,
            day_ord,
            is_maker,
            keep_open_on_block,
            is_real_quote,
            &mut qty,
            &mut exec_px,
            &mut spread_cost,
            &mut impact_cost,
            &mut fee,
            &mut tax,
        )?
        else {
            return Ok(false);
        };

        if order.order_type == OrderType::Limit
            && order.side.sign() * (exec_px - order.limit_price)
                > rel_tol(exec_px.max(order.limit_price).max(1e-15))
        {
            if !is_maker {
                self.handle_taker_limit_breach(&order, &spec, base_price, exec_px, is_real_quote)?;
            }
            return Ok(false);
        }
        self.record_fill_volume_cap(s, &spec, qty, trade_tick_vol);
        if tax_rounding(&spec, day_ord).is_some() {
            self.compute_fees(order_id, s, order.side, qty, exec_px, day_ord, is_maker, true);
        }

        if snap.cross_ticket_reduce {
            self.apply_cross_ticket_reduce_fill(
                data,
                order_id,
                bar_idx,
                qty,
                exec_px,
                base_price,
                fee,
                tax,
                spread_cost,
                impact_cost,
                phase,
                partial_reason,
            )?;
        } else {
            self.apply_fill_and_postprocess(
                data,
                order_id,
                bar_idx,
                qty,
                exec_px,
                base_price,
                fee,
                tax,
                spread_cost,
                impact_cost,
                phase,
                partial_reason,
            )?;
        }
        Ok(true)
    }

    #[allow(clippy::too_many_arguments)]
    fn apply_cross_ticket_reduce_fill(
        &mut self,
        data: Option<&BarMatrixData>,
        order_id: u64,
        bar_idx: i64,
        qty: f64,
        exec_px: f64,
        base_price: f64,
        fee: f64,
        tax: f64,
        spread_cost: f64,
        impact_cost: f64,
        phase: u8,
        partial_reason: Option<String>,
    ) -> Result<(), String> {
        let Some(order_clone) = self.venue.find_active_order(order_id).cloned() else {
            return Ok(());
        };
        let s = order_clone.symbol_idx;
        let open_ns = match data {
            Some(d) if bar_idx >= 0 && (bar_idx as usize) < d.n_bars => {
                d.bar_open_ns(bar_idx as usize, s)
            }
            _ => self.event_ns,
        };
        let bar_open_px = data.and_then(|d| {
            if bar_idx >= 0 && (bar_idx as usize) < d.n_bars && d.is_valid(bar_idx as usize, s) {
                Some(d.raw_open_at(bar_idx as usize, s))
            } else {
                None
            }
        });
        let t1_sell = is_t_plus_1(&self.ledger.specs[s])
            && order_clone.side == OrderSide::Sell
            && !order_clone.is_delisting_exit
            && !order_clone.is_liquidation;
        let sign = order_clone.side.sign();
        let fx_now = self.fx_cache[s];
        let tax_fx_now = self.tax_fx_cache[s];

        let mut rem = qty;
        let mut rem_fee = fee;
        let mut rem_tax = tax;
        let mut rem_spread = spread_cost;
        let mut rem_impact = impact_cost;
        let mut total_filled = 0.0_f64;
        let mut first_pid = 0u64;

        let rem_tol = rel_tol(qty);
        while rem > rem_tol {
            let next_ticket = self.ledger.positions.iter().find_map(|p| {
                if p.symbol_idx == s
                    && p.qty != 0.0
                    && p.qty * sign < 0.0
                    && (order_clone.position_side == PositionSide::Net
                        || p.position_side == order_clone.position_side)
                {
                    let avail = if t1_sell {
                        p.sellable_qty.max(0.0).min(p.qty.abs())
                    } else {
                        p.qty.abs()
                    };
                    if avail > rem_tol {
                        Some((p.position_id, p.position_side, avail))
                    } else {
                        None
                    }
                } else {
                    None
                }
            });
            let Some((target_pid, target_pside, avail)) = next_ticket else {
                break;
            };
            let chunk = rem.min(avail);
            let frac = if rem <= chunk + rem_tol {
                1.0
            } else {
                (chunk / rem).clamp(0.0, 1.0)
            };
            let c_fee = rem_fee * frac;
            let c_tax = rem_tax * frac;
            let c_spread = rem_spread * frac;
            let c_impact = rem_impact * frac;
            rem_fee -= c_fee;
            rem_tax -= c_tax;
            rem_spread -= c_spread;
            rem_impact -= c_impact;

            let mut chunk_order = order_clone.clone();
            chunk_order.position_id = target_pid;
            chunk_order.position_side = target_pside;

            let (position_id, _closed_qty, _opened_qty, pos_closed, closed_trade) =
                self.ledger.apply_fill(
                    &chunk_order,
                    bar_idx,
                    open_ns,
                    self.event_ns,
                    chunk,
                    exec_px,
                    c_fee,
                    c_tax,
                    c_spread,
                    c_impact,
                    fx_now,
                    tax_fx_now,
                    phase,
                    bar_open_px,
                    self.config.lightweight,
                );
            if first_pid == 0 {
                first_pid = position_id;
            }
            if let Some(tr) = closed_trade {
                self.record_trade(tr)?;
            }
            if pos_closed {
                let cancelled = self.venue.cancel_attached_for_closed_position(
                    s,
                    position_id,
                    order_id,
                    true,
                    self.config.lightweight,
                );
                for c in cancelled {
                    self.push_venue_event(VenueEvent::OrderCancelled(c));
                }
            } else if let Some(pidx) =
                self.ledger
                    .find_position_index(s, target_pside, position_id)
            {
                let rem_abs = self.ledger.positions[pidx].qty.abs();
                self.venue.resize_attached_orders(
                    s,
                    position_id,
                    order_id,
                    true,
                    rem_abs,
                    self.config.lightweight,
                );
            }

            if !self.config.lightweight || self.hooks.on_fill {
                let fill = FillRs {
                    fill_id: self.venue.alloc_fill_id(),
                    order_id: order_clone.order_id,
                    position_id,
                    symbol_idx: s,
                    symbol: self.ledger.specs[s].symbol.clone(),
                    instrument_id: self.ledger.specs[s].instrument_id.clone(),
                    side: order_clone.side,
                    position_side: target_pside,
                    qty: chunk,
                    price: exec_px,
                    base_price,
                    bar_idx,
                    bar_open_time_ns: open_ns,
                    fill_time_ns: self.event_ns,
                    fee: c_fee,
                    tax: c_tax,
                    spread_cost: c_spread,
                    impact_cost: c_impact,
                    tag: order_clone.tag.clone(),
                    is_liquidation: order_clone.is_liquidation,
                    fx_rate: fx_now,
                };
                self.record_fill(fill)?;
            }

            total_filled += chunk;
            rem -= chunk;
        }

        if total_filled <= 0.0 {
            return Ok(());
        }
        let pos_now_zero = self
            .ledger
            .total_opposite_ticket_qty(s, order_clone.side, order_clone.position_side)
            <= rem_tol;
        let spec_vol_cap = self.ledger.specs[s].volume_cap_pct.unwrap_or(0.0) > 0.0;
        let updated_order = self.venue.apply_fill_to_order(
            order_id,
            first_pid,
            bar_idx,
            self.event_ns,
            total_filled,
            exec_px,
            pos_now_zero,
            spec_vol_cap,
            partial_reason,
            self.config.lightweight,
        );
        let oco_group = updated_order.as_ref().map_or(0, |o| o.oco_group);
        if oco_group != 0 {
            let order_done = updated_order.as_ref().is_none_or(|o| {
                o.status.is_terminal() || o.remaining_qty() <= rel_tol(o.qty)
            }) || pos_now_zero;
            let oco_cancelled = if order_done {
                self.venue
                    .cancel_oco_siblings(order_id, oco_group, self.config.lightweight)
            } else {
                let rem_ord = updated_order.as_ref().map_or(0.0, |o| o.remaining_qty());
                let target_rem = if order_clone.reduce_only {
                    let opp_rem = self.ledger.total_opposite_ticket_qty(
                        s,
                        order_clone.side,
                        order_clone.position_side,
                    );
                    rem_ord.min(opp_rem)
                } else {
                    rem_ord
                };
                self.venue.resize_oco_siblings(
                    order_id,
                    oco_group,
                    target_rem,
                    self.config.lightweight,
                )
            };
            for c in oco_cancelled {
                self.push_venue_event(VenueEvent::OrderCancelled(c));
            }
        }
        self.venue.recompute_has_open_orders();
        self.flush_terminal_orders_to_sink()?;

        if let Some(ord) = updated_order {
            if ord.status == crate::types::OrderStatus::PartiallyFilled
                && !ord.reason.is_empty()
                && self.hooks.on_order_rejected
            {
                self.pending_callbacks
                    .push(CallbackDispatch::OnOrderRejected(ord.clone()));
            }
            if self.hooks.on_order_status && !ord.is_liquidation {
                self.pending_callbacks
                    .push(CallbackDispatch::OnOrderStatus(ord));
            }
        }
        Ok(())
    }

    #[allow(clippy::too_many_arguments)]
    fn spawn_or_resize_bracket_children(
        &mut self,
        data: Option<&BarMatrixData>,
        ord: &OrderRs,
        position_id: u64,
        qty: f64,
        opened_qty: f64,
        exec_px: f64,
        phase: u8,
    ) -> Result<(), String> {
        let s = ord.symbol_idx;
        let has_trail_sl = ord.order_type != OrderType::TrailingStop
            && (ord.trail_offset > 0.0 || ord.trail_pct > 0.0);
        let has_sl_child = ord.stop_loss > 0.0 || has_trail_sl;
        if !(has_sl_child || ord.take_profit > 0.0) || opened_qty <= 0.0 {
            return Ok(());
        }
        let pos_qty_now = self
            .ledger
            .find_position_index(s, ord.position_side, position_id)
            .map_or(0.0, |idx| self.ledger.positions[idx].qty);
        let pos_abs_now = pos_qty_now.abs();
        let child_pos_side = if self.ledger.position_mode == PositionMode::DualSide {
            if pos_qty_now > 0.0 {
                PositionSide::Long
            } else {
                PositionSide::Short
            }
        } else {
            ord.position_side
        };
        // On subsequent partial fill tranches of the SAME bracket entry order, increment
        // existing live SL/TP children instead of spawning duplicate orphaned OCO pairs!
        let (existing_sl, existing_tp) = self.venue.increment_bracket_children(
            ord.order_id,
            position_id,
            opened_qty,
            pos_abs_now,
            self.config.lightweight,
        );
        let is_subsequent_tranche_with_open_prior =
            ord.filled_qty > qty + rel_tol(ord.filled_qty)
                && pos_abs_now > opened_qty + rel_tol(pos_abs_now);
        if existing_sl != 0 || existing_tp != 0 || is_subsequent_tranche_with_open_prior {
            return Ok(());
        }

        let child_side = if pos_qty_now > 0.0 {
            OrderSide::Sell
        } else {
            OrderSide::Buy
        };
        let gid = if has_sl_child && ord.take_profit > 0.0 {
            self.venue.next_oco_group()
        } else {
            0
        };
        let mut sl_id = 0;
        let mut tp_id = 0;
        if has_sl_child {
            let (sl_type, sl_lim, sl_trig, sl_to, sl_tpct) = if has_trail_sl {
                (
                    OrderType::TrailingStop,
                    0.0,
                    0.0,
                    ord.trail_offset,
                    ord.trail_pct,
                )
            } else if ord.stop_limit_price.is_finite() && ord.stop_limit_price > 0.0 {
                (
                    OrderType::StopLimit,
                    ord.stop_limit_price,
                    ord.stop_loss,
                    0.0,
                    0.0,
                )
            } else {
                (OrderType::StopMarket, 0.0, ord.stop_loss, 0.0, 0.0)
            };
            let mut sl_req = OrderRequest::new(s, child_side, sl_type, opened_qty);
            sl_req.trigger_price = sl_trig;
            sl_req.limit_price = sl_lim;
            sl_req.trail_offset = sl_to;
            sl_req.trail_pct = sl_tpct;
            sl_req.reduce_only = true;
            sl_req.trigger_basis = ord.stop_trigger_basis;
            sl_req.position_side = child_pos_side;
            sl_req.position_id = position_id;
            sl_req.tag = "exit:stop".to_string();
            sl_req.oco_group = gid;
            sl_req.parent_id = ord.order_id;
            sl_req.is_strategy_risk_order = true;
            sl_req.is_full_close = true;
            sl_req.allow_same_bar_phase2 = phase < 3;
            sl_req.immediate_direct = true;
            if let Some(sl_ord) = self.submit_order_from_strategy(data, sl_req)? {
                sl_id = sl_ord.order_id;
                if has_trail_sl
                    && !self.has_live_real_quote[s]
                    && exec_px.is_finite()
                    && exec_px > 0.0
                {
                    self.venue
                        .reset_trailing_anchor(sl_id, exec_px, self.config.lightweight);
                }
            }
        }
        if ord.take_profit > 0.0 {
            let mut tp_req = OrderRequest::new(s, child_side, OrderType::TakeProfit, opened_qty);
            tp_req.trigger_price = ord.take_profit;
            tp_req.reduce_only = true;
            tp_req.trigger_basis = ord.stop_trigger_basis;
            tp_req.position_side = child_pos_side;
            tp_req.position_id = position_id;
            tp_req.tag = "exit:target".to_string();
            tp_req.oco_group = gid;
            tp_req.parent_id = ord.order_id;
            tp_req.is_strategy_risk_order = true;
            tp_req.is_full_close = true;
            tp_req.allow_same_bar_phase2 = phase < 3 && !(phase == 2 && self.in_coarse_ohlc);
            tp_req.immediate_direct = true;
            if let Some(tp_ord) = self.submit_order_from_strategy(data, tp_req)? {
                tp_id = tp_ord.order_id;
            }
        }
        if let Some(pidx) = self
            .ledger
            .find_position_index(s, child_pos_side, position_id)
        {
            if sl_id > 0 {
                self.ledger.positions[pidx].sl_order_id = sl_id;
            }
            if tp_id > 0 {
                self.ledger.positions[pidx].tp_order_id = tp_id;
            }
        }
        Ok(())
    }

    #[allow(clippy::too_many_arguments)]
    pub(super) fn apply_fill_and_postprocess(
        &mut self,
        data: Option<&BarMatrixData>,
        order_id: u64,
        bar_idx: i64,
        qty: f64,
        exec_px: f64,
        base_price: f64,
        fee: f64,
        tax: f64,
        spread_cost: f64,
        impact_cost: f64,
        phase: u8,
        partial_reason: Option<String>,
    ) -> Result<(), String> {
        let Some(order_clone) = self.venue.find_active_order(order_id).cloned() else {
            return Ok(());
        };
        let s = order_clone.symbol_idx;
        let open_ns = match data {
            Some(d) if bar_idx >= 0 && (bar_idx as usize) < d.n_bars => {
                d.bar_open_ns(bar_idx as usize, s)
            }
            _ => self.event_ns,
        };
        let bar_open_px = data.and_then(|d| {
            if bar_idx >= 0 && (bar_idx as usize) < d.n_bars && d.is_valid(bar_idx as usize, s) {
                Some(d.raw_open_at(bar_idx as usize, s))
            } else {
                None
            }
        });

        let (position_id, _closed_qty, opened_qty, pos_closed, closed_trade) =
            self.ledger.apply_fill(
                &order_clone,
                bar_idx,
                open_ns,
                self.event_ns,
                qty,
                exec_px,
                fee,
                tax,
                spread_cost,
                impact_cost,
                self.fx_cache[s],
                self.tax_fx_cache[s],
                phase,
                bar_open_px,
                self.config.lightweight,
            );
        if let Some(tr) = closed_trade {
            self.record_trade(tr)?;
        }

        // Cancel or resize attached children (isolated by position_id in BOTH TICKET and DUAL_SIDE)
        let by_position_id = self.ledger.position_mode != PositionMode::Net;
        if pos_closed {
            let cancelled = self.venue.cancel_attached_for_closed_position(
                s,
                position_id,
                order_id,
                by_position_id,
                self.config.lightweight,
            );
            for c in cancelled {
                self.push_venue_event(VenueEvent::OrderCancelled(c));
            }
        } else if let Some(pidx) =
            self.ledger
                .find_position_index(s, order_clone.position_side, position_id)
        {
            let rem_abs = self.ledger.positions[pidx].qty.abs();
            self.venue.resize_attached_orders(
                s,
                position_id,
                order_id,
                by_position_id,
                rem_abs,
                self.config.lightweight,
            );
        }

        // Update order filled_qty & status
        let pos_now_zero = self
            .ledger
            .find_position_index(s, order_clone.position_side, position_id)
            .is_none_or(|idx| self.ledger.positions[idx].qty == 0.0);
        let spec_vol_cap = self.ledger.specs[s].volume_cap_pct.unwrap_or(0.0) > 0.0;

        let updated_order = self.venue.apply_fill_to_order(
            order_id,
            position_id,
            bar_idx,
            self.event_ns,
            qty,
            exec_px,
            pos_now_zero,
            spec_vol_cap,
            partial_reason,
            self.config.lightweight,
        );

        let oco_group = updated_order.as_ref().map_or(0, |o| o.oco_group);
        if oco_group != 0 {
            let order_done = updated_order.as_ref().is_none_or(|o| {
                o.status.is_terminal() || o.remaining_qty() <= rel_tol(o.qty)
            }) || (order_clone.reduce_only && pos_now_zero);
            let oco_cancelled = if order_done {
                self.venue
                    .cancel_oco_siblings(order_id, oco_group, self.config.lightweight)
            } else {
                let rem_ord = updated_order.as_ref().map_or(0.0, |o| o.remaining_qty());
                let target_rem = if order_clone.reduce_only {
                    let pos_rem_abs = self
                        .ledger
                        .find_position_index(s, order_clone.position_side, position_id)
                        .map_or(0.0, |idx| self.ledger.positions[idx].qty.abs());
                    rem_ord.min(pos_rem_abs)
                } else {
                    rem_ord
                };
                self.venue.resize_oco_siblings(
                    order_id,
                    oco_group,
                    target_rem,
                    self.config.lightweight,
                )
            };
            for c in oco_cancelled {
                self.push_venue_event(VenueEvent::OrderCancelled(c));
            }
        }

        // Spawn or resize Bracket SL/TP children immediately on entry fill (bound to `position_id`!)
        if let Some(ref ord) = updated_order {
            self.spawn_or_resize_bracket_children(
                data,
                ord,
                position_id,
                qty,
                opened_qty,
                exec_px,
                phase,
            )?;
        }

        self.venue.recompute_has_open_orders();
        self.flush_terminal_orders_to_sink()?;

        // Emit fill record & callbacks
        if !self.config.lightweight || self.hooks.on_fill {
            let fill = FillRs {
                fill_id: self.venue.alloc_fill_id(),
                order_id: order_clone.order_id,
                position_id,
                symbol_idx: s,
                symbol: self.ledger.specs[s].symbol.clone(),
                instrument_id: self.ledger.specs[s].instrument_id.clone(),
                side: order_clone.side,
                position_side: order_clone.position_side,
                qty,
                price: exec_px,
                base_price,
                bar_idx,
                bar_open_time_ns: open_ns,
                fill_time_ns: self.event_ns,
                fee,
                tax,
                spread_cost,
                impact_cost,
                tag: order_clone.tag.clone(),
                is_liquidation: order_clone.is_liquidation,
                fx_rate: self.fx_cache[s],
            };
            self.record_fill(fill)?;
        }

        if let Some(ord) = updated_order {
            if ord.status == crate::types::OrderStatus::PartiallyFilled
                && !ord.reason.is_empty()
                && self.hooks.on_order_rejected
            {
                self.pending_callbacks
                    .push(CallbackDispatch::OnOrderRejected(ord.clone()));
            }
            if self.hooks.on_order_status && !ord.is_liquidation {
                self.pending_callbacks
                    .push(CallbackDispatch::OnOrderStatus(ord));
            }
        }
        Ok(())
    }
}
