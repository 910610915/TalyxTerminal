//! Callback-safe order command submission, modification, cancellation, venue event routing,
//! and streaming table / sink recording for `SimulationCore`.
use crate::bar_data::BarMatrixData;
use crate::engine::{CallbackDispatch, SimulationCore};
use crate::ledger::PortfolioLedger;
use crate::rules::round_qty;
use crate::types::{
    FillRs, IntrabarMode, LedgerEntryRs, OrderRequest, OrderRs, OrderSide, OrderType, PositionMode,
    PositionSide, TradeRecordRs, TriggerBasis,
};
use crate::venue::{validate_order_prices, SimulatedVenue, VenueEvent};

impl SimulationCore {
    pub fn submit_order_from_strategy(
        &mut self,
        data: Option<&BarMatrixData>,
        mut req: OrderRequest,
    ) -> Result<Option<OrderRs>, String> {
        if self.warmup_mode {
            return Ok(None);
        }
        if self.ledger.bankrupt && !req.is_liquidation {
            return Ok(None);
        }
        if req.symbol_idx >= self.ledger.specs.len() {
            return Ok(None);
        }
        let symbol_idx = req.symbol_idx;
        if self.reentry_depth > self.config.max_reentry_depth {
            let oid = self.venue.alloc_order_id();
            let mut rej = SimulatedVenue::make_order_from_request(
                oid,
                self.ledger.specs[symbol_idx].symbol.clone(),
                &req,
                self.current_bar,
                self.current_bar,
                self.event_ns,
                self.event_ns,
            );
            rej.status = crate::types::OrderStatus::Rejected;
            rej.reason = "reentry_depth_exceeded".to_string();
            self.venue
                .record_rejected_order(rej.clone(), self.config.lightweight);
            self.flush_terminal_orders_to_sink()?;
            if self.reentry_depth <= self.config.max_reentry_depth + 1 {
                self.push_order_rejected_cb(rej.clone());
            }
            return Ok(Some(rej));
        }

        let spec = self.ledger.specs[symbol_idx].clone();
        if !req.is_liquidation && !req.is_delisting_exit {
            if !req.qty.is_finite() || req.qty <= 0.0 {
                self.record_skipped(
                    symbol_idx,
                    format!(
                        "skipped_non_positive_qty:{} (raw_qty={:.6})",
                        spec.symbol, req.qty
                    ),
                );
                return Ok(None);
            }
            if let Err(reason) = validate_order_prices(
                req.order_type,
                req.side,
                req.limit_price,
                req.trigger_price,
                req.stop_loss,
                req.take_profit,
                req.stop_limit_price,
                req.trail_offset,
                req.trail_pct,
            ) {
                self.record_skipped(symbol_idx, format!("skipped_{reason}:{}", spec.symbol));
                return Ok(None);
            }
        }
        if data.is_none() || self.config.intrabar_mode == IntrabarMode::Tick {
            if req.trigger_basis != TriggerBasis::Last {
                self.maybe_warn_tick_mark_index_trigger(symbol_idx, req.trigger_basis);
            } else if req.stop_trigger_basis != TriggerBasis::Last
                && (req.stop_loss > 0.0
                    || req.take_profit > 0.0
                    || req.trail_offset > 0.0
                    || req.trail_pct > 0.0)
            {
                self.maybe_warn_tick_mark_index_trigger(symbol_idx, req.stop_trigger_basis);
            }
        }
        let pos_qty = if self.ledger.position_mode == PositionMode::Ticket
            && req.position_id == 0
            && (req.reduce_only || (req.side == OrderSide::Sell && !self.config.shorting_allowed))
        {
            let opp = self
                .ledger
                .total_opposite_ticket_qty(symbol_idx, req.side, req.position_side);
            if opp > 0.0 {
                if req.side == OrderSide::Sell {
                    opp
                } else {
                    -opp
                }
            } else {
                0.0
            }
        } else {
            self.ledger
                .resolve_position_index_for_order(
                    symbol_idx,
                    req.side,
                    req.position_side,
                    req.position_id,
                    req.reduce_only,
                )
                .map_or(0.0, |pidx| self.ledger.positions[pidx].qty)
        };

        // Membership gate
        if let Some(d) = data {
            if d.membership.is_some()
                && !req.is_liquidation
                && !req.is_delisting_exit
                && !d.is_member(self.visible_bar, symbol_idx)
            {
                if pos_qty * req.side.sign() >= 0.0 || req.qty > pos_qty.abs() {
                    self.record_skipped(symbol_idx, format!("outside_universe:{}", spec.symbol));
                    return Ok(None);
                }
                req.reduce_only = true;
            }
        }

        // Enforce shorting="off"
        if req.side == OrderSide::Sell && !self.config.shorting_allowed && !req.is_liquidation {
            if pos_qty <= 0.0 {
                self.record_skipped(symbol_idx, format!("shorting_disabled:{}", spec.symbol));
                return Ok(None);
            }
            if req.qty > pos_qty {
                req.qty = pos_qty;
                req.is_full_close = true;
            }
            req.reduce_only = true;
        }

        // Lot-size floor rounding
        if !req.is_liquidation && !req.is_delisting_exit {
            let (rounded_qty, skip_reason) =
                round_qty(&spec, req.qty, req.is_full_close, pos_qty, req.side);
            if rounded_qty <= 0.0 {
                self.record_skipped(
                    symbol_idx,
                    format!(
                        "skipped_{}:{} (raw_qty={:.6})",
                        skip_reason.unwrap_or("below_min_lot"),
                        spec.symbol,
                        req.qty
                    ),
                );
                return Ok(None);
            }
            req.qty = rounded_qty;
        }

        let oid = self.venue.alloc_order_id();
        let active_bar = (self.config.trade_from_bar as i64).max(if req.allow_same_bar_phase2 {
            self.current_bar
        } else {
            self.current_bar + 1
        });
        let latency_ns = if req.is_liquidation || req.is_delisting_exit || req.parent_id != 0 {
            0
        } else {
            self.config.latency_ns
        };
        let activate_time_ns = self.event_ns.saturating_add(latency_ns);

        let mut order = SimulatedVenue::make_order_from_request(
            oid,
            spec.symbol,
            &req,
            self.current_bar,
            active_bar,
            self.event_ns,
            activate_time_ns,
        );
        if latency_ns > 0 {
            order.status = crate::types::OrderStatus::Pending;
        }
        let handle = order.clone();
        if req.immediate_direct {
            let allow_close_queue = self.config.event_mode == crate::types::EventMode::Bars;
            let bar_mode =
                allow_close_queue && self.config.intrabar_mode != IntrabarMode::Tick;
            let bid = self
                .live_bids
                .get(symbol_idx)
                .copied()
                .filter(|v| v.is_finite() && *v > 0.0);
            let ask = self
                .live_asks
                .get(symbol_idx)
                .copied()
                .filter(|v| v.is_finite() && *v > 0.0);
            let ev = self.venue.admit_order_direct(
                order,
                bar_mode,
                allow_close_queue,
                self.config.lightweight,
                bid,
                ask,
            );
            if !req.is_liquidation {
                self.push_venue_event(ev);
            }
            self.flush_terminal_orders_to_sink()?;
        } else {
            self.venue.enqueue_submit(order, activate_time_ns);
        }
        Ok(Some(handle))
    }

    pub fn cancel_order_from_strategy(&mut self, order_id: u64, reason: String) -> bool {
        if self.warmup_mode {
            return false;
        }
        self.venue
            .enqueue_cancel(order_id, reason, self.event_ns, self.config.latency_ns)
    }

    pub fn cancel_all_from_strategy(&mut self, symbol_idx: Option<usize>, reason: String) -> usize {
        if self.warmup_mode {
            return 0;
        }
        let targets: Vec<u64> = self
            .venue
            .visible_open_orders(symbol_idx)
            .into_iter()
            .map(|o| o.order_id)
            .collect();
        let mut count = 0;
        for oid in targets {
            if self.cancel_order_from_strategy(oid, reason.clone()) {
                count += 1;
            }
        }
        count
    }

    #[allow(clippy::too_many_arguments)]
    pub fn modify_order_from_strategy(
        &mut self,
        order_id: u64,
        qty: Option<f64>,
        limit_price: Option<f64>,
        trigger_price: Option<f64>,
        stop_loss: Option<f64>,
        take_profit: Option<f64>,
        trail_offset: Option<f64>,
        trail_pct: Option<f64>,
    ) -> bool {
        if self.warmup_mode {
            return false;
        }
        if let Some(q) = qty {
            if !q.is_finite() || q <= 0.0 {
                return false;
            }
        }
        if let Some(lp) = limit_price {
            if !lp.is_finite() || lp <= 0.0 {
                return false;
            }
        }
        if let Some(tp) = trigger_price {
            if !tp.is_finite() || tp <= 0.0 {
                return false;
            }
        }
        if let Some(sl) = stop_loss {
            if !sl.is_finite() || sl < 0.0 {
                return false;
            }
        }
        if let Some(tkp) = take_profit {
            if !tkp.is_finite() || tkp < 0.0 {
                return false;
            }
        }
        if let Some(to) = trail_offset {
            if !to.is_finite() || to < 0.0 {
                return false;
            }
        }
        if let Some(tpct) = trail_pct {
            if !tpct.is_finite() || tpct < 0.0 {
                return false;
            }
        }
        let eff_ns = self.event_ns.saturating_add(self.config.latency_ns);
        self.venue.enqueue_modify(
            order_id,
            qty,
            limit_price,
            trigger_price,
            stop_loss,
            take_profit,
            trail_offset,
            trail_pct,
            eff_ns,
        )
    }

    /// Atomically attach, modify, or cancel protective SL / TP orders on an open position
    /// (matching MT5 `PositionModify` across `NET`, `DUAL_SIDE`, and `TICKET` modes).
    /// - `stop_loss` / `take_profit`: `None` = unchanged, `Some(0.0)` = cancel, `Some(px > 0)` = set/modify.
    #[allow(clippy::too_many_arguments)]
    pub fn modify_position_from_strategy(
        &mut self,
        data: Option<&BarMatrixData>,
        symbol_idx: Option<usize>,
        position_id: Option<u64>,
        position_side: Option<PositionSide>,
        stop_loss: Option<f64>,
        take_profit: Option<f64>,
        trigger_basis: Option<TriggerBasis>,
    ) -> Result<bool, String> {
        if self.warmup_mode || self.ledger.bankrupt {
            return Ok(false);
        }
        if stop_loss.is_none() && take_profit.is_none() {
            return Ok(false);
        }
        if let Some(sl) = stop_loss {
            if !sl.is_finite() || sl < 0.0 {
                return Ok(false);
            }
        }
        if let Some(tp) = take_profit {
            if !tp.is_finite() || tp < 0.0 {
                return Ok(false);
            }
        }

        // Resolve target open position uniquely across net / dual_side / ticket
        let pidx = if let Some(pid) = position_id.filter(|&id| id > 0) {
            let Some(i) = self
                .ledger
                .positions
                .iter()
                .position(|p| p.position_id == pid && p.qty != 0.0)
            else {
                return Ok(false);
            };
            if let Some(s) = symbol_idx {
                if self.ledger.positions[i].symbol_idx != s {
                    return Ok(false);
                }
            }
            i
        } else if let Some(s) = symbol_idx {
            if s >= self.ledger.specs.len() {
                return Ok(false);
            }
            match self.ledger.position_mode {
                PositionMode::Net => {
                    let Some(i) = self
                        .ledger
                        .positions
                        .iter()
                        .position(|p| p.symbol_idx == s && p.qty != 0.0)
                    else {
                        return Ok(false);
                    };
                    i
                }
                PositionMode::DualSide => {
                    if let Some(ps) = position_side.filter(|&ps| ps != PositionSide::Net) {
                        let Some(i) = self.ledger.positions.iter().position(|p| {
                            p.symbol_idx == s && p.position_side == ps && p.qty != 0.0
                        }) else {
                            return Ok(false);
                        };
                        i
                    } else {
                        let matches: Vec<usize> = self
                            .ledger
                            .positions
                            .iter()
                            .enumerate()
                            .filter(|(_, p)| p.symbol_idx == s && p.qty != 0.0)
                            .map(|(i, _)| i)
                            .collect();
                        match matches.as_slice() {
                            [] => return Ok(false),
                            [only] => *only,
                            _ => {
                                return Err(format!(
                                    "{}: both long and short positions are open; pass position_id or position_side to modify_position.",
                                    self.ledger.specs[s].symbol
                                ));
                            }
                        }
                    }
                }
                PositionMode::Ticket => {
                    let matches: Vec<usize> = self
                        .ledger
                        .positions
                        .iter()
                        .enumerate()
                        .filter(|(_, p)| p.symbol_idx == s && p.qty != 0.0)
                        .map(|(i, _)| i)
                        .collect();
                    match matches.as_slice() {
                        [] => return Ok(false),
                        [only] => *only,
                        _ => {
                            return Err(format!(
                                "{}: multiple open tickets exist; pass position_id to modify_position.",
                                self.ledger.specs[s].symbol
                            ));
                        }
                    }
                }
            }
        } else {
            return Ok(false);
        };

        let s = self.ledger.positions[pidx].symbol_idx;
        let pid = self.ledger.positions[pidx].position_id;
        let pside = self.ledger.positions[pidx].position_side;
        let pos_qty = self.ledger.positions[pidx].qty;
        let cur_sl_id = self.ledger.positions[pidx].sl_order_id;
        let cur_tp_id = self.ledger.positions[pidx].tp_order_id;
        let exit_side = if pos_qty > 0.0 {
            OrderSide::Sell
        } else {
            OrderSide::Buy
        };
        let exit_qty = pos_qty.abs();
        let eff_basis = trigger_basis.unwrap_or(self.config.default_trigger_basis);

        let visible = self.venue.visible_open_orders(Some(s));
        let find_live_risk = |stored_id: u64, is_tp: bool| -> Option<OrderRs> {
            if stored_id > 0 {
                if let Some(o) = visible.iter().find(|o| o.order_id == stored_id) {
                    return Some(o.clone());
                }
            }
            visible
                .iter()
                .find(|o| {
                    o.is_strategy_risk_order
                        && o.reduce_only
                        && o.side == exit_side
                        && (o.position_id == pid
                            || (self.ledger.position_mode == PositionMode::Net
                                && o.position_id == 0))
                        && if is_tp {
                            o.order_type == OrderType::TakeProfit
                        } else {
                            matches!(
                                o.order_type,
                                OrderType::StopMarket
                                    | OrderType::StopLimit
                                    | OrderType::TrailingStop
                            )
                        }
                })
                .cloned()
        };

        let existing_sl = find_live_risk(cur_sl_id, false);
        let existing_tp = find_live_risk(cur_tp_id, true);
        let mut final_sl_id = existing_sl.as_ref().map_or(0, |o| o.order_id);
        let mut final_tp_id = existing_tp.as_ref().map_or(0, |o| o.order_id);
        let existing_oco = existing_sl
            .as_ref()
            .map_or(0, |o| o.oco_group)
            .max(existing_tp.as_ref().map_or(0, |o| o.oco_group));
        let mut changed = false;

        if let Some(sl_val) = stop_loss {
            if sl_val <= 0.0 {
                if final_sl_id > 0 {
                    if self.cancel_order_from_strategy(
                        final_sl_id,
                        "modify_position_clear_sl".to_string(),
                    ) {
                        changed = true;
                    }
                    final_sl_id = 0;
                }
            } else if let Some(ref cur) = existing_sl {
                if matches!(cur.order_type, OrderType::StopMarket | OrderType::StopLimit) {
                    if self.modify_order_from_strategy(
                        cur.order_id,
                        None,
                        None,
                        Some(sl_val),
                        None,
                        None,
                        None,
                        None,
                    ) {
                        changed = true;
                    }
                } else {
                    // Replace TrailingStop with fixed StopMarket at `sl_val`
                    self.cancel_order_from_strategy(
                        cur.order_id,
                        "modify_position_replace_sl".to_string(),
                    );
                    let mut sl_req =
                        OrderRequest::new(s, exit_side, OrderType::StopMarket, exit_qty);
                    sl_req.trigger_price = sl_val;
                    sl_req.reduce_only = true;
                    sl_req.trigger_basis = eff_basis;
                    sl_req.position_side = pside;
                    sl_req.position_id = pid;
                    sl_req.tag = "exit:stop".to_string();
                    sl_req.is_strategy_risk_order = true;
                    sl_req.is_full_close = true;
                    if let Some(ord) = self.submit_order_from_strategy(data, sl_req)? {
                        final_sl_id = ord.order_id;
                        changed = true;
                    } else {
                        final_sl_id = 0;
                    }
                }
            } else {
                let mut sl_req = OrderRequest::new(s, exit_side, OrderType::StopMarket, exit_qty);
                sl_req.trigger_price = sl_val;
                sl_req.reduce_only = true;
                sl_req.trigger_basis = eff_basis;
                sl_req.position_side = pside;
                sl_req.position_id = pid;
                sl_req.tag = "exit:stop".to_string();
                sl_req.is_strategy_risk_order = true;
                sl_req.is_full_close = true;
                if let Some(ord) = self.submit_order_from_strategy(data, sl_req)? {
                    final_sl_id = ord.order_id;
                    changed = true;
                }
            }
        }

        if let Some(tp_val) = take_profit {
            if tp_val <= 0.0 {
                if final_tp_id > 0 {
                    if self.cancel_order_from_strategy(
                        final_tp_id,
                        "modify_position_clear_tp".to_string(),
                    ) {
                        changed = true;
                    }
                    final_tp_id = 0;
                }
            } else if let Some(ref cur) = existing_tp {
                if self.modify_order_from_strategy(
                    cur.order_id,
                    None,
                    None,
                    Some(tp_val),
                    None,
                    None,
                    None,
                    None,
                ) {
                    changed = true;
                }
            } else {
                let mut tp_req = OrderRequest::new(s, exit_side, OrderType::TakeProfit, exit_qty);
                tp_req.trigger_price = tp_val;
                tp_req.reduce_only = true;
                tp_req.trigger_basis = eff_basis;
                tp_req.position_side = pside;
                tp_req.position_id = pid;
                tp_req.tag = "exit:target".to_string();
                tp_req.is_strategy_risk_order = true;
                tp_req.is_full_close = true;
                if let Some(ord) = self.submit_order_from_strategy(data, tp_req)? {
                    final_tp_id = ord.order_id;
                    changed = true;
                }
            }
        }

        // Maintain atomic OCO linkage between SL and TP on this position
        let light = self.config.lightweight;
        if final_sl_id > 0 && final_tp_id > 0 {
            let gid = if existing_oco > 0 {
                existing_oco
            } else {
                self.venue.next_oco_group()
            };
            self.venue.set_order_oco_group(final_sl_id, gid, light);
            self.venue.set_order_oco_group(final_tp_id, gid, light);
        } else if final_sl_id > 0 && take_profit == Some(0.0) {
            self.venue.set_order_oco_group(final_sl_id, 0, light);
        } else if final_tp_id > 0 && stop_loss == Some(0.0) {
            self.venue.set_order_oco_group(final_tp_id, 0, light);
        }

        self.ledger.positions[pidx].sl_order_id = final_sl_id;
        self.ledger.positions[pidx].tp_order_id = final_tp_id;
        Ok(changed)
    }

    pub(super) fn resolve_pos_qty_for_order(ledger: &PortfolioLedger, o: &OrderRs) -> f64 {
        let sym_idx = o.symbol_idx;
        if ledger.position_mode == PositionMode::Ticket && o.reduce_only && o.position_id == 0 {
            let opp = ledger.total_opposite_ticket_qty(sym_idx, o.side, o.position_side);
            if opp > 0.0 {
                if o.side == OrderSide::Sell {
                    opp
                } else {
                    -opp
                }
            } else {
                0.0
            }
        } else {
            ledger
                .resolve_position_index_for_order(
                    sym_idx,
                    o.side,
                    o.position_side,
                    o.position_id,
                    o.reduce_only,
                )
                .map_or(0.0, |pidx| ledger.positions[pidx].qty)
        }
    }

    /// Drain commands queued during the just-completed strategy callback.
    pub fn drain_strategy_commands(&mut self, bar_mode: bool) -> Result<(), String> {
        let allow_close_queue = self.config.event_mode == crate::types::EventMode::Bars;
        let ledger = &self.ledger;
        let events = self.venue.drain_pending_commands(
            self.event_ns,
            bar_mode,
            allow_close_queue,
            self.config.lightweight,
            &self.live_bids,
            &self.live_asks,
            &ledger.specs,
            |o| Self::resolve_pos_qty_for_order(ledger, o),
        );
        for ev in events {
            self.push_venue_event(ev);
        }
        self.flush_terminal_orders_to_sink()
    }

    /// Drain due `in_flight_commands` whose `effective_time_ns <= now_ns`.
    pub fn drain_in_flight_commands(&mut self, bar_mode: bool) -> Result<(), String> {
        self.drain_in_flight_commands_filtered(bar_mode, None)
    }

    /// Drain due `in_flight_commands` targeting a specific symbol whose `effective_time_ns <= now_ns`.
    pub fn drain_in_flight_commands_for_symbol(
        &mut self,
        sym_idx: usize,
        bar_mode: bool,
    ) -> Result<(), String> {
        self.drain_in_flight_commands_filtered(bar_mode, Some(sym_idx))
    }

    fn drain_in_flight_commands_filtered(
        &mut self,
        bar_mode: bool,
        sym_filter: Option<usize>,
    ) -> Result<(), String> {
        let allow_close_queue = self.config.event_mode == crate::types::EventMode::Bars;
        let ledger = &self.ledger;
        let events = self.venue.process_due_in_flight(
            self.event_ns,
            bar_mode,
            allow_close_queue,
            self.config.lightweight,
            &self.live_bids,
            &self.live_asks,
            &ledger.specs,
            sym_filter,
            |o| Self::resolve_pos_qty_for_order(ledger, o),
        );
        for ev in events {
            self.push_venue_event(ev);
        }
        self.flush_terminal_orders_to_sink()
    }

    pub fn handoff_cancel_orders(
        &mut self,
        reason: &str,
        preserve_attached_protective: bool,
    ) -> Result<(), String> {
        let light = self.config.lightweight;
        let cancelled =
            self.venue
                .cancel_all_now(None, reason, preserve_attached_protective, light);
        for c in cancelled {
            self.push_venue_event(VenueEvent::OrderCancelled(c));
        }
        self.flush_terminal_orders_to_sink()
    }

    fn record_skipped(&mut self, sym_idx: usize, text: String) {
        if !self.config.lightweight {
            self.pending_callbacks.push(CallbackDispatch::Log {
                ts_ms: self.event_ns / 1_000_000,
                kind: "OrderSkipped".to_string(),
                instrument: Some(self.ledger.specs[sym_idx].symbol.clone()),
                text,
            });
        }
    }

    pub(crate) fn push_venue_event(&mut self, ev: VenueEvent) {
        match ev {
            VenueEvent::OrderAccepted(o) => {
                if self.hooks.on_order_accepted {
                    self.pending_callbacks
                        .push(CallbackDispatch::OnOrderAccepted(o.clone()));
                }
                if self.hooks.on_order_status {
                    self.pending_callbacks
                        .push(CallbackDispatch::OnOrderStatus(o));
                }
            }
            VenueEvent::OrderModified(o) => {
                if self.hooks.on_order_modified {
                    self.pending_callbacks
                        .push(CallbackDispatch::OnOrderModified(o.clone()));
                }
                if self.hooks.on_order_status {
                    self.pending_callbacks
                        .push(CallbackDispatch::OnOrderStatus(o));
                }
            }
            VenueEvent::OrderCancelled(o) => {
                if self.hooks.on_order_cancelled {
                    self.pending_callbacks
                        .push(CallbackDispatch::OnOrderCancelled(o.clone()));
                }
                if self.hooks.on_order_status {
                    self.pending_callbacks
                        .push(CallbackDispatch::OnOrderStatus(o));
                }
            }
            VenueEvent::OrderRejected(o) => self.push_order_rejected_cb(o),
            VenueEvent::OrderStatusLegacy(o) => {
                if self.hooks.on_order_status {
                    self.pending_callbacks
                        .push(CallbackDispatch::OnOrderStatus(o));
                }
            }
        }
    }

    pub(super) fn push_order_rejected_cb(&mut self, o: OrderRs) {
        if self.hooks.on_order_rejected {
            self.pending_callbacks
                .push(CallbackDispatch::OnOrderRejected(o));
        } else if self.hooks.on_order_status {
            self.pending_callbacks
                .push(CallbackDispatch::OnOrderStatus(o));
        }
    }

    /// Flush all newly terminal orders immediately to the streaming Parquet sink (strict error propagation!).
    pub fn flush_terminal_orders_to_sink(&mut self) -> Result<(), String> {
        if self.parquet_sink.is_none() || !self.venue.has_terminal_outbox() {
            return Ok(());
        }
        let terminal = self.venue.drain_terminal_orders();
        if let Some(ref mut sink) = self.parquet_sink {
            for ord in terminal {
                sink.push_order(ord)?;
            }
        }
        Ok(())
    }

    pub(super) fn record_ledger_entry(&mut self, entry: LedgerEntryRs) -> Result<(), String> {
        if self.config.lightweight {
            return Ok(());
        }
        if let Some(ref mut sink) = self.parquet_sink {
            sink.push_ledger(entry)?;
        } else {
            self.ledger_entries.push(entry);
        }
        Ok(())
    }

    pub(super) fn record_fill(&mut self, fill: FillRs) -> Result<(), String> {
        if !self.config.lightweight {
            if let Some(ref mut sink) = self.parquet_sink {
                sink.push_fill(fill.clone())?;
            } else {
                self.fills.push(fill.clone());
            }
        }
        if self.hooks.on_fill && !fill.is_liquidation {
            self.pending_callbacks.push(CallbackDispatch::OnFill(fill));
        }
        Ok(())
    }

    pub(super) fn record_trade(&mut self, trade: TradeRecordRs) -> Result<(), String> {
        if !self.config.lightweight {
            if let Some(ref mut sink) = self.parquet_sink {
                sink.push_trade(trade)?;
            } else {
                self.trades.push(trade);
            }
        }
        Ok(())
    }
}
