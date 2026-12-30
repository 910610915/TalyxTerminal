//! Maintenance margin checks, forced liquidations, and bankruptcy handling for `SimulationCore`.
use std::collections::HashMap;

use crate::bar_data::BarMatrixData;
use crate::engine::SimulationCore;
use crate::ledger::QuoteVal;
use crate::rules::{can_fill_bar, execution_price, round_to_tick, tick_size, TickRoundMode};
use crate::types::{OrderRequest, OrderSide, OrderType, PositionSide, WarningRs, DAY_NS};
use crate::venue::{SimulatedVenue, VenueEvent};

impl SimulationCore {
    fn margin_buffer(&self, valuation: &[QuoteVal]) -> f64 {
        self.ledger.equity_at(valuation, &self.fx_cache)
            - self
                .ledger
                .maintenance_margin_at(valuation, &self.fx_cache, &self.margin_fx_cache)
    }

    #[allow(clippy::too_many_arguments)]
    pub fn check_margin(
        &mut self,
        data: Option<&BarMatrixData>,
        bar: i64,
        valuation: &[QuoteVal],
        execution: &[QuoteVal],
        phase: u8,
        previous: Option<&[QuoteVal]>,
        previous_raw: Option<&[QuoteVal]>,
    ) -> Result<bool, String> {
        if !self.ledger.has_positions {
            return Ok(false);
        }
        if !self.liquidation_possible {
            let eq = self.ledger.equity_at(execution, &self.fx_cache);
            if eq <= 0.0 {
                self.trigger_bankruptcy(data, bar, eq, phase)?;
                return Ok(true);
            }
            return Ok(false);
        }
        let end = self.margin_buffer(valuation);
        if end > 0.0 {
            return Ok(false);
        }
        let mut alpha = 1.0;
        if let Some(prev) = previous {
            let start = self.margin_buffer(prev);
            alpha = if start > 0.0 {
                start / (start - end)
            } else {
                0.0
            };
        }
        let mut open_prices: Vec<(usize, f64)> = Vec::new();
        let mut deferred_syms: Vec<usize> = Vec::new();
        let active_syms: Vec<usize> = {
            let mut syms: Vec<usize> = self
                .ledger
                .active_indices
                .iter()
                .map(|&i| self.ledger.positions[i].symbol_idx)
                .collect();
            syms.sort_unstable();
            syms.dedup();
            syms
        };
        for s in active_syms {
            let net_qty = self.ledger.net_qty_for_symbol(s);
            let is_valid = match data {
                Some(d) => bar >= 0 && (bar as usize) < d.n_bars && d.is_valid(bar as usize, s),
                None => {
                    let qpx = execution[s].mark_price_for(net_qty);
                    qpx.is_finite() && qpx > 0.0
                }
            };
            if !is_valid {
                deferred_syms.push(s);
                continue;
            }
            let mut price = execution[s].mark_price_for(net_qty);
            if let Some(prev_r) = previous_raw {
                let before = prev_r[s].mark_price_for(net_qty);
                let level = before + alpha * (price - before);
                let day_ord = data.map_or(
                    (self.event_ns.div_euclid(DAY_NS) + 719_163) as i32,
                    |d| d.session_id(bar as usize, s),
                );
                let tick = tick_size(&self.ledger.specs[s], level, day_ord);
                let mode = if net_qty > 0.0 {
                    TickRoundMode::Ceil
                } else {
                    TickRoundMode::Floor
                };
                let rounded = round_to_tick(level, tick, mode);
                price = rounded.clamp(before.min(price), before.max(price));
            }
            open_prices.push((s, price));
        }
        if open_prices.len() > 1 && previous.is_some() {
            self.venue.assumptions.joint_extremes += 1;
        }
        self.liquidate_all_positions(data, bar, &open_prices, &deferred_syms, phase, execution)?;
        Ok(true)
    }

    #[allow(clippy::too_many_arguments)]
    pub(super) fn close_all_for_liquidation(
        &mut self,
        data: Option<&BarMatrixData>,
        bar: i64,
        liq_prices: &[(usize, f64)],
        phase: u8,
        quotes_override: Option<&[QuoteVal]>,
        respect_price_limits: bool,
    ) -> Result<(), String> {
        let price_map: HashMap<usize, f64> = liq_prices.iter().copied().collect();
        let targets: Vec<(usize, u64, PositionSide, f64, f64)> = self
            .ledger
            .positions
            .iter()
            .filter(|p| p.qty != 0.0 && price_map.contains_key(&p.symbol_idx))
            .map(|p| {
                (
                    p.symbol_idx,
                    p.position_id,
                    p.position_side,
                    p.qty,
                    p.last_valid_price,
                )
            })
            .collect();

        for (s, pid, pside, qty_signed, lvp) in targets {
            let mut liq_px = if let Some(qs) = quotes_override {
                if qs[s].is_real_quote {
                    qs[s].mark_price_for(qty_signed)
                } else {
                    price_map[&s]
                }
            } else {
                price_map[&s]
            };
            if !liq_px.is_finite() || liq_px <= 0.0 {
                liq_px = lvp;
            }
            let side = if qty_signed > 0.0 {
                OrderSide::Sell
            } else {
                OrderSide::Buy
            };
            let qty = qty_signed.abs();
            let spec = self.ledger.specs[s].clone();
            if respect_price_limits {
                if let Some(d) = data {
                    if bar >= 0 && (bar as usize) < d.n_bars {
                        let b = bar as usize;
                        if can_fill_bar(
                            &spec,
                            side,
                            false,
                            d.is_valid(b, s),
                            d.raw_open_at(b, s),
                            d.raw_high_at(b, s),
                            d.raw_low_at(b, s),
                            d.raw_close_at(b, s),
                            d.raw_volume_at(b, s),
                            liq_px,
                            d.lower_limit_at(b, s),
                            d.upper_limit_at(b, s),
                            phase,
                        )
                        .is_err()
                        {
                            continue;
                        }
                    }
                }
            }
            let oid = self.venue.alloc_order_id();
            let mut req = OrderRequest::new(s, side, OrderType::Market, qty);
            req.position_side = pside;
            req.position_id = pid;
            req.reduce_only = true;
            req.tag = "exit:liquidation".to_string();
            req.is_full_close = true;
            req.is_liquidation = true;
            let order = SimulatedVenue::make_order_from_request(
                oid,
                spec.symbol.clone(),
                &req,
                bar,
                bar,
                self.event_ns,
                self.event_ns,
            );
            self.venue
                .push_internal_open_order(order, self.config.lightweight);

            let day_ord = data.map_or(
                (self.event_ns.div_euclid(DAY_NS) + 719_163) as i32,
                |d| {
                    if bar >= 0 && (bar as usize) < d.n_bars {
                        d.session_id(bar as usize, s)
                    } else {
                        (self.event_ns.div_euclid(DAY_NS) + 719_163) as i32
                    }
                },
            );
            let is_real_q = quotes_override.is_some_and(|qs| {
                qs[s].is_real_quote && {
                    let qpx = qs[s].mark_price_for(qty_signed);
                    qpx.is_finite() && qpx > 0.0
                }
            });
            let (imp_vol, imp_adv) = match data {
                Some(d) if bar >= 0 && (bar as usize) < d.n_bars => (
                    d.impact_vol_at(bar as usize, s),
                    d.impact_adv_at(bar as usize, s),
                ),
                _ => (0.0, 0.0),
            };
            let (mut exec_px, spread_cost, impact_cost) = execution_price(
                &spec,
                side,
                liq_px,
                qty,
                imp_vol,
                imp_adv,
                false,
                self.config.cost_multiple,
                is_real_q,
            );
            if !exec_px.is_finite() || exec_px <= 0.0 {
                exec_px = liq_px;
            }
            let (fee, tax) = self.compute_fees(oid, s, side, qty, exec_px, day_ord, false, true);
            self.apply_fill_and_postprocess(
                data,
                oid,
                bar,
                qty,
                exec_px,
                liq_px,
                fee,
                tax,
                spread_cost,
                impact_cost,
                phase,
                None,
            )?;
        }
        Ok(())
    }

    fn liquidate_all_positions(
        &mut self,
        data: Option<&BarMatrixData>,
        bar: i64,
        liq_prices: &[(usize, f64)],
        deferred_syms: &[usize],
        phase: u8,
        execution: &[QuoteVal],
    ) -> Result<(), String> {
        if !liq_prices.is_empty() {
            self.close_all_for_liquidation(data, bar, liq_prices, phase, Some(execution), true)?;
            for &(s, _) in liq_prices {
                let has_any = self
                    .ledger
                    .positions
                    .iter()
                    .any(|p| p.symbol_idx == s && p.qty != 0.0);
                if has_any {
                    self.pending_liquidation_syms.insert(s);
                } else {
                    self.pending_liquidation_syms.remove(&s);
                }
            }
        }
        for &s in deferred_syms {
            if self.ledger.net_qty_for_symbol(s) != 0.0
                || self
                    .ledger
                    .positions
                    .iter()
                    .any(|p| p.symbol_idx == s && p.qty != 0.0)
            {
                self.pending_liquidation_syms.insert(s);
            }
        }
        let cancelled = self
            .venue
            .cancel_all_now(None, "liquidation", false, self.config.lightweight);
        for c in cancelled {
            self.push_venue_event(VenueEvent::OrderCancelled(c));
        }
        self.flush_terminal_orders_to_sink()?;

        if self.pending_liquidation_syms.is_empty() {
            if self.ledger.cash <= 0.0 {
                self.trigger_bankruptcy(data, bar, self.ledger.cash, phase)?;
            }
        } else {
            let eq_now = self.ledger.equity_at(execution, &self.fx_cache);
            if eq_now <= 0.0 {
                self.trigger_bankruptcy(data, bar, eq_now, phase)?;
            }
        }
        Ok(())
    }

    pub fn trigger_bankruptcy(
        &mut self,
        data: Option<&BarMatrixData>,
        bar: i64,
        mut raw_equity: f64,
        phase: u8,
    ) -> Result<(), String> {
        if self.ledger.bankrupt {
            return Ok(());
        }
        if self.ledger.has_positions {
            let mut liq_prices: Vec<(usize, f64)> = Vec::new();
            let active_syms: Vec<usize> = {
                let mut v: Vec<usize> = self
                    .ledger
                    .active_indices
                    .iter()
                    .map(|&i| self.ledger.positions[i].symbol_idx)
                    .collect();
                v.sort_unstable();
                v.dedup();
                v
            };
            for s in active_syms {
                let net_q = self.ledger.net_qty_for_symbol(s);
                let lvp = self
                    .ledger
                    .positions
                    .iter()
                    .find(|p| p.symbol_idx == s && p.last_valid_price > 0.0)
                    .map_or(0.0, |p| p.last_valid_price);
                let px = if let Some(d) = data {
                    if bar >= 0 && (bar as usize) < d.n_bars && d.is_valid(bar as usize, s) {
                        let b = bar as usize;
                        if phase == 1 {
                            d.raw_open_at(b, s)
                        } else if phase == 2 {
                            if net_q > 0.0 {
                                d.raw_low_at(b, s)
                            } else {
                                d.raw_high_at(b, s)
                            }
                        } else {
                            d.raw_close_at(b, s)
                        }
                    } else {
                        lvp
                    }
                } else {
                    let qpx = self.event_quotes[s].mark_price_for(net_q);
                    if qpx.is_finite() && qpx > 0.0 {
                        qpx
                    } else {
                        lvp
                    }
                };
                liq_prices.push((s, px));
            }
            let use_real_quotes =
                data.is_none() || self.has_live_real_quote.iter().any(|&v| v);
            let q_snap = if use_real_quotes {
                Some(self.event_quotes.clone())
            } else {
                None
            };
            self.close_all_for_liquidation(data, bar, &liq_prices, phase, q_snap.as_deref(), false)?;
            raw_equity = raw_equity.min(self.ledger.cash);
        }
        self.pending_liquidation_syms.clear();
        self.ledger.bankrupt = true;
        self.ledger.bankrupt_bar = Some(bar);
        self.ledger.bankruptcy_deficit = raw_equity.min(0.0);
        self.ledger.cash = 0.0;
        self.ledger
            .cash_by_ccy
            .insert(self.ledger.currency.clone(), 0.0);
        let cancelled = self
            .venue
            .cancel_all_now(None, "bankrupt", false, self.config.lightweight);
        for c in cancelled {
            self.push_venue_event(VenueEvent::OrderCancelled(c));
        }
        self.flush_terminal_orders_to_sink()?;
        let t_ms = data
            .and_then(|d| {
                (bar >= 0 && (bar as usize) < d.n_bars)
                    .then(|| d.open_times_ns[bar as usize] / 1_000_000)
            })
            .unwrap_or(self.event_ns / 1_000_000);
        self.warnings.push(WarningRs {
            code: "bankrupt".to_string(),
            severity: "strong".to_string(),
            symbol: None,
            bar: Some(bar),
            time_ms: Some(t_ms),
            stale_trading_days: None,
            deficit: Some(self.ledger.bankruptcy_deficit),
            stop_first: None,
            joint_extremes: None,
            hedged_ohlc_ambiguity: None,
            message: format!(
                "Account equity fell to {:.2} <= 0; trading permanently halted.",
                raw_equity
            ),
        });
        Ok(())
    }
}
