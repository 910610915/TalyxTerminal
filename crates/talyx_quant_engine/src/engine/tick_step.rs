//! Real-time tick / trade venue processing, mark/index price triggers,
//! and tick-end forced position close for `SimulationCore`.
use crate::bar_data::BarMatrixData;
use crate::engine::SimulationCore;
use crate::ledger::{PortfolioLedger, QuoteVal};
use crate::matcher::PricePointMatcher;
use crate::streaming::HistorySample;
use crate::types::{OrderRequest, OrderSide, OrderType, PositionSide, TickRecord, TriggerBasis};

impl SimulationCore {
    fn tick_valuation_quotes(&self) -> Vec<QuoteVal> {
        let mut q = self.event_quotes.clone();
        for s in 0..q.len() {
            if self.use_mark_by_sym[s]
                && self.live_mark[s].is_finite()
                && self.live_mark[s] > 0.0
            {
                q[s] = QuoteVal::from_single(self.live_mark[s]);
            }
        }
        q
    }

    /// Apply a causal Mark-Price event in pure-tick mode (updates `live_mark`, evaluates perp
    /// liquidation margin against mark while executing at live quotes, and triggers Mark-basis stops).
    pub fn apply_mark_price_tick(&mut self, sym_idx: usize, price: f64) -> Result<(), String> {
        if sym_idx >= self.ledger.specs.len() || !price.is_finite() || price <= 0.0 {
            return Ok(());
        }
        self.live_mark[sym_idx] = price;
        if self.warmup_mode || self.ledger.bankrupt {
            return Ok(());
        }
        if self.ledger.has_positions && self.liquidation_possible && self.use_mark_by_sym[sym_idx] {
            let val_q = self.tick_valuation_quotes();
            if self
                .ledger
                .is_margin_breached(&val_q, &self.fx_cache, &self.margin_fx_cache)
            {
                let exec_q = self.event_quotes.clone();
                self.check_margin(None, self.current_bar, &val_q, &exec_q, 2, None, None)?;
            }
        }
        if self.venue.has_open_book() && !self.ledger.bankrupt {
            let q = self.event_quotes[sym_idx];
            if q.last.is_finite() && q.last > 0.0 {
                let (bid, ask) = if q.is_real_quote {
                    (q.bid, q.ask)
                } else {
                    (q.last, q.last)
                };
                PricePointMatcher::match_price_point_filtered(
                    self,
                    None,
                    self.current_bar,
                    sym_idx,
                    bid,
                    ask,
                    q.is_real_quote,
                    None,
                    Some(TriggerBasis::Mark),
                )?;
            }
        }
        Ok(())
    }

    /// Apply a causal Index-Price event in pure-tick mode (updates `live_index` and triggers Index-basis stops).
    pub fn apply_index_price_tick(&mut self, sym_idx: usize, price: f64) -> Result<(), String> {
        if sym_idx >= self.ledger.specs.len() || !price.is_finite() || price <= 0.0 {
            return Ok(());
        }
        self.live_index[sym_idx] = price;
        if self.warmup_mode || self.ledger.bankrupt {
            return Ok(());
        }
        if self.venue.has_open_book() {
            let q = self.event_quotes[sym_idx];
            if q.last.is_finite() && q.last > 0.0 {
                let (bid, ask) = if q.is_real_quote {
                    (q.bid, q.ask)
                } else {
                    (q.last, q.last)
                };
                PricePointMatcher::match_price_point_filtered(
                    self,
                    None,
                    self.current_bar,
                    sym_idx,
                    bid,
                    ask,
                    q.is_real_quote,
                    None,
                    Some(TriggerBasis::Index),
                )?;
            }
        }
        Ok(())
    }

    #[inline]
    pub fn process_tick_record(
        &mut self,
        rec: &TickRecord,
        record_history: bool,
    ) -> Result<bool, String> {
        self.process_tick_record_with_bar(rec, record_history, None)
    }

    /// Process ONE `TickRecord` with optional enclosing `BarMatrixData` context (`intrabar="tick"`).
    /// Respects `warmup_mode`, validates price finiteness (never matches invalid/missing symbol quotes),
    /// and propagates all Parquet sink write errors cleanly.
    #[inline]
    pub fn process_tick_record_with_bar(
        &mut self,
        rec: &TickRecord,
        record_history: bool,
        data: Option<&BarMatrixData>,
    ) -> Result<bool, String> {
        self.ticks_processed += 1;
        let s = rec.symbol_idx as usize;
        if s >= self.ledger.specs.len() {
            return Ok(false);
        }
        self.event_ns = rec.ts_ns;
        let is_quote = rec.kind == 0;
        let (bid, ask, mid, trade_vol) = if is_quote {
            let b = rec.price_a;
            let a = rec.price_b;
            if !(b.is_finite() && b > 0.0 && a.is_finite() && a > 0.0) {
                return Ok(false);
            }
            self.live_bids[s] = b;
            self.live_asks[s] = a;
            let m = 0.5 * (b + a);
            self.live_last[s] = m;
            self.event_quotes[s] = QuoteVal::from_quote(b, a);
            self.has_live_real_quote[s] = true;
            (b, a, m, None)
        } else {
            let p = rec.price_a;
            if !(p.is_finite() && p > 0.0) {
                return Ok(false);
            }
            let sz = rec.price_b;
            let clean_sz = if sz.is_finite() && sz > 0.0 { sz } else { 0.0 };
            if rec.ts_ns == self.last_trade_vol_ts[s] {
                self.trade_vol_avail[s] += clean_sz;
            } else {
                self.last_trade_vol_ts[s] = rec.ts_ns;
                self.trade_vol_avail[s] = clean_sz;
                self.trade_vol_used[s] = 0.0;
            }
            self.live_bids[s] = p;
            self.live_asks[s] = p;
            self.live_last[s] = p;
            self.event_quotes[s] = QuoteVal::from_single(p);
            self.has_live_real_quote[s] = false;
            (p, p, p, Some(clean_sz))
        };

        // Dynamically refresh MT5 CFD base-currency `margin_fx_cache` from live tick price
        if self.base_margin_ccy_by_sym[s]
            && !self.has_explicit_margin_fx[s]
            && data.is_none_or(|d| d.margin_fx_rates.is_none())
        {
            let mfx = mid * self.fx_cache[s];
            if mfx.is_finite() && mfx > 0.0 {
                self.margin_fx_cache[s] = mfx;
            }
        }

        if record_history {
            self.history_buf.push(
                s,
                HistorySample {
                    ts_ns: rec.ts_ns,
                    open: mid,
                    high: ask,
                    low: bid,
                    close: mid,
                    volume: trade_vol.unwrap_or(rec.aux as f64),
                    turnover: mid * trade_vol.unwrap_or(0.0),
                    bid,
                    ask,
                },
            );
        }
        if !self.stream_indicators.is_empty() {
            self.stream_indicators
                .update_price(s, mid, trade_vol.unwrap_or(0.0));
        }

        if self.warmup_mode {
            return Ok(false);
        }

        if !self.ledger.bankrupt {
            if self.venue.has_in_flight() {
                self.drain_in_flight_commands(false)?;
            }
            // Complete any deferred liquidation waiting for symbol `s`'s first valid tick
            if self.pending_liquidation_syms.contains(&s) {
                let net_q = self.ledger.net_qty_for_symbol(s);
                let liq_px = self.event_quotes[s].mark_price_for(net_q);
                let q_snap = self.event_quotes.clone();
                self.close_all_for_liquidation(
                    data,
                    self.current_bar,
                    &[(s, liq_px)],
                    2,
                    Some(&q_snap),
                    true,
                )?;
                let has_any = self
                    .ledger
                    .positions
                    .iter()
                    .any(|p| p.symbol_idx == s && p.qty != 0.0);
                if !has_any {
                    self.pending_liquidation_syms.remove(&s);
                }
                let eq_now = self.ledger.equity_at(&self.event_quotes, &self.fx_cache);
                if self.pending_liquidation_syms.is_empty() {
                    if eq_now <= 0.0 || (!self.ledger.has_positions && self.ledger.cash <= 0.0) {
                        let deficit = if !self.ledger.has_positions {
                            self.ledger.cash
                        } else {
                            eq_now
                        };
                        self.trigger_bankruptcy(data, self.current_bar, deficit, 2)?;
                    }
                } else if eq_now <= 0.0 {
                    self.trigger_bankruptcy(data, self.current_bar, eq_now, 2)?;
                }
            }
            if !self.ledger.bankrupt && self.ledger.has_positions {
                let track_exc = !self.config.lightweight;
                for &idx in &self.ledger.active_indices {
                    let pos = &mut self.ledger.positions[idx];
                    if pos.symbol_idx == s {
                        let px = self.event_quotes[s].mark_price_for(pos.qty);
                        if px.is_finite() && px > 0.0 {
                            pos.last_valid_price = px;
                            if track_exc {
                                PortfolioLedger::update_excursion(pos, px);
                            }
                        }
                    }
                }
                if self.liquidation_possible {
                    let use_mark_any = self.use_mark_by_sym.iter().any(|&u| u);
                    if use_mark_any {
                        let val_q = self.tick_valuation_quotes();
                        if self.ledger.is_margin_breached(
                            &val_q,
                            &self.fx_cache,
                            &self.margin_fx_cache,
                        ) {
                            let exec_q = self.event_quotes.clone();
                            self.check_margin(
                                data,
                                self.current_bar,
                                &val_q,
                                &exec_q,
                                2,
                                None,
                                None,
                            )?;
                        }
                    } else if self.ledger.is_margin_breached(
                        &self.event_quotes,
                        &self.fx_cache,
                        &self.margin_fx_cache,
                    ) {
                        let q_snap = self.event_quotes.clone();
                        self.check_margin(data, self.current_bar, &q_snap, &q_snap, 2, None, None)?;
                    }
                } else if !self.all_active_positions_fully_paid_cash_long() {
                    let eq = self.ledger.equity_at(&self.event_quotes, &self.fx_cache);
                    if eq <= 0.0 {
                        self.trigger_bankruptcy(data, self.current_bar, eq, 2)?;
                    }
                }
            }
            if self.venue.has_open_book() && !self.ledger.bankrupt {
                PricePointMatcher::match_price_point(
                    self,
                    data,
                    self.current_bar,
                    s,
                    bid,
                    ask,
                    is_quote,
                    trade_vol,
                )?;
            }
        }
        Ok(!self.pending_callbacks.is_empty())
    }

    /// Close all active positions at the end of a pure-tick / trade run when `config.exit_at_end` is enabled.
    pub fn close_all_positions_at_tick_end(&mut self, end_ts_ns: i64) -> Result<(), String> {
        if !self.config.exit_at_end || self.ledger.bankrupt || !self.ledger.has_positions {
            return Ok(());
        }
        if end_ts_ns > 0 {
            self.event_ns = end_ts_ns;
        }
        let active_positions: Vec<(usize, u64, PositionSide, f64)> = self
            .ledger
            .active_indices
            .iter()
            .map(|&i| {
                let p = &self.ledger.positions[i];
                (p.symbol_idx, p.position_id, p.position_side, p.qty)
            })
            .collect();
        for (s, pid, pside, q) in active_positions {
            if q == 0.0 {
                continue;
            }
            let side = if q > 0.0 {
                OrderSide::Sell
            } else {
                OrderSide::Buy
            };
            let mut px = self.event_quotes[s].mark_price_for(q);
            let is_real_q = self.has_live_real_quote[s] && px.is_finite() && px > 0.0;
            if !px.is_finite() || px <= 0.0 {
                px = self
                    .ledger
                    .find_position_index(s, pside, pid)
                    .map_or(0.0, |idx| self.ledger.positions[idx].last_valid_price);
            }
            if !px.is_finite() || px <= 0.0 {
                continue;
            }
            let mut req = OrderRequest::new(s, side, OrderType::Market, q.abs());
            req.reduce_only = true;
            req.position_side = pside;
            req.position_id = pid;
            req.tag = "exit:handoff".to_string();
            req.is_full_close = true;
            req.allow_same_bar_phase2 = true;
            req.immediate_direct = true;
            if let Some(ord) = self.submit_order_from_strategy(None, req)? {
                self.try_fill_order(
                    None,
                    ord.order_id,
                    self.current_bar,
                    px,
                    3,
                    false,
                    false,
                    is_real_q,
                    None,
                )?;
            }
        }
        Ok(())
    }
}
