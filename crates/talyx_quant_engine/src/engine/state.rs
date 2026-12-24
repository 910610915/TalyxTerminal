//! Warmup isolation, continuous walk-forward snapshot/restore, causal FX resolution,
//! equity/price inspection, and unified post-run finalization for `SimulationCore`.
use std::collections::HashMap;

use crate::bar_data::BarMatrixData;
use crate::engine::{SimulationCore, WarmupIsolationStash};
use crate::ledger::PortfolioLedger;
use crate::types::{
    IntrabarMode, PortfolioSnapshot, PositionMode, PositionRs, PositionSide, WarningRs,
};

impl SimulationCore {
    /// Temporarily stash carried portfolio & venue state during bar walk-forward indicator
    /// warmup so strategies warming up on `[w_start, te_s)` never see future carried positions,
    /// cash, or orders from `te_s`.
    pub fn begin_warmup_isolation(&mut self) {
        self.warmup_mode = true;
        if self.warmup_stash.is_some() {
            return;
        }
        let n_syms = self.ledger.specs.len();
        let flat_positions = match self.ledger.position_mode {
            PositionMode::Net => (0..n_syms)
                .map(|s| {
                    PositionRs::new(
                        (s + 1) as u64,
                        s,
                        self.ledger.specs[s].symbol.clone(),
                        PositionSide::Net,
                    )
                })
                .collect(),
            PositionMode::DualSide => {
                let mut v = Vec::with_capacity(n_syms * 2);
                for s in 0..n_syms {
                    v.push(PositionRs::new(
                        (s * 2 + 1) as u64,
                        s,
                        self.ledger.specs[s].symbol.clone(),
                        PositionSide::Long,
                    ));
                    v.push(PositionRs::new(
                        (s * 2 + 2) as u64,
                        s,
                        self.ledger.specs[s].symbol.clone(),
                        PositionSide::Short,
                    ));
                }
                v
            }
            PositionMode::Ticket => Vec::new(),
        };
        let mut flat_ccy = HashMap::new();
        flat_ccy.insert(self.ledger.currency.clone(), self.ledger.initial_capital);
        let stash = WarmupIsolationStash {
            cash: std::mem::replace(&mut self.ledger.cash, self.ledger.initial_capital),
            cash_by_ccy: std::mem::replace(&mut self.ledger.cash_by_ccy, flat_ccy),
            positions: std::mem::replace(&mut self.ledger.positions, flat_positions),
            active_indices: std::mem::take(&mut self.ledger.active_indices),
            has_positions: std::mem::replace(&mut self.ledger.has_positions, false),
            bankrupt: std::mem::replace(&mut self.ledger.bankrupt, false),
            bankruptcy_deficit: std::mem::replace(&mut self.ledger.bankruptcy_deficit, 0.0),
            bankrupt_bar: self.ledger.bankrupt_bar.take(),
            venue: self.venue.stash_for_warmup(),
            event_quotes: self.event_quotes.clone(),
            live_bids: self.live_bids.clone(),
            live_asks: self.live_asks.clone(),
            live_last: self.live_last.clone(),
            live_mark: self.live_mark.clone(),
            live_index: self.live_index.clone(),
            has_live_real_quote: self.has_live_real_quote.clone(),
            prev_session_id: std::mem::replace(&mut self.prev_session_id, vec![-1; n_syms]),
            fx_cache: self.fx_cache.clone(),
            tax_fx_cache: self.tax_fx_cache.clone(),
            margin_fx_cache: self.margin_fx_cache.clone(),
            has_explicit_margin_fx: self.has_explicit_margin_fx.clone(),
            last_trade_vol_ts: self.last_trade_vol_ts.clone(),
            trade_vol_avail: self.trade_vol_avail.clone(),
            trade_vol_used: self.trade_vol_used.clone(),
            timers: self.timers.clone(),
            ticks_processed: self.ticks_processed,
            callbacks_dispatched: self.callbacks_dispatched,
            current_bar: self.current_bar,
            visible_bar: self.visible_bar,
            event_ns: self.event_ns,
        };
        self.warmup_stash = Some(stash);
    }

    /// Restore stashed carried portfolio & venue state immediately after walk-forward warmup.
    pub fn end_warmup_isolation(&mut self) {
        self.warmup_mode = false;
        if let Some(st) = self.warmup_stash.take() {
            self.ledger.cash = st.cash;
            self.ledger.cash_by_ccy = st.cash_by_ccy;
            self.ledger.positions = st.positions;
            self.ledger.active_indices = st.active_indices;
            self.ledger.has_positions = st.has_positions;
            self.ledger.bankrupt = st.bankrupt;
            self.ledger.bankruptcy_deficit = st.bankruptcy_deficit;
            self.ledger.bankrupt_bar = st.bankrupt_bar;
            self.venue.restore_from_warmup(st.venue);
            self.event_quotes = st.event_quotes;
            self.live_bids = st.live_bids;
            self.live_asks = st.live_asks;
            self.live_last = st.live_last;
            self.live_mark = st.live_mark;
            self.live_index = st.live_index;
            self.has_live_real_quote = st.has_live_real_quote;
            self.prev_session_id = st.prev_session_id;
            self.fx_cache = st.fx_cache;
            self.tax_fx_cache = st.tax_fx_cache;
            self.margin_fx_cache = st.margin_fx_cache;
            self.has_explicit_margin_fx = st.has_explicit_margin_fx;
            self.last_trade_vol_ts = st.last_trade_vol_ts;
            self.trade_vol_avail = st.trade_vol_avail;
            self.trade_vol_used = st.trade_vol_used;
            self.timers = st.timers;
            self.ticks_processed = st.ticks_processed;
            self.callbacks_dispatched = st.callbacks_dispatched;
            self.current_bar = st.current_bar;
            self.visible_bar = st.visible_bar;
            self.event_ns = st.event_ns;
        }
    }

    // ── Snapshot / Restore for Continuous Carried-Position WF ─────────────────

    pub fn snapshot_state(&self) -> PortfolioSnapshot {
        let mut pending_liq: Vec<usize> = self.pending_liquidation_syms.iter().copied().collect();
        pending_liq.sort_unstable();
        let mut tax_notes: Vec<(u64, i32, f64, f64)> = self
            .venue
            .tax_notes
            .iter()
            .map(|(&oid, &(day, val, tax))| (oid, day, val, tax))
            .collect();
        tax_notes.sort_unstable_by_key(|t| t.0);
        PortfolioSnapshot {
            cash: self.ledger.cash,
            currency: self.ledger.currency.clone(),
            position_mode: self.ledger.position_mode,
            bankrupt: self.ledger.bankrupt,
            bankruptcy_deficit: self.ledger.bankruptcy_deficit,
            bankrupt_bar: self.ledger.bankrupt_bar,
            positions: self.ledger.positions.clone(),
            protective_orders: self.venue.protective_orders_snapshot(),
            next_order_id: self.venue.next_order_id,
            next_fill_id: self.venue.next_fill_id,
            next_trade_id: self.ledger.next_trade_id,
            next_oco_id: self.venue.next_oco_id,
            next_position_id: self.ledger.next_position_id,
            next_ca_idx: self.next_ca_idx.clone(),
            next_funding_idx: self.next_funding_idx.clone(),
            prev_session_id: self.prev_session_id.clone(),
            pending_liquidation_syms: pending_liq,
            total_fees: self.ledger.total_fees,
            total_tax: self.ledger.total_tax,
            total_spread: self.ledger.total_spread,
            total_impact: self.ledger.total_impact,
            total_funding: self.ledger.total_funding,
            total_swap: self.ledger.total_swap,
            total_borrow: self.ledger.total_borrow,
            total_margin_interest: self.ledger.total_margin_interest,
            total_traded_notional: self.ledger.total_traded_notional,
            peak_bar_equity: self.ledger.peak_bar_equity,
            intraday_max_dd: self.ledger.intraday_max_dd,
            intraday_peak_gross: self.ledger.intraday_peak_gross,
            intraday_peak_net_abs: self.ledger.intraday_peak_net_abs,
            intraday_peak_margin: self.ledger.intraday_peak_margin,
            intraday_peak_maint_margin: self.ledger.intraday_peak_maint_margin,
            margin_interest_charged_bar: self.margin_interest_charged_bar,
            margin_interest_charged_session: self.margin_interest_charged_session,
            tax_notes,
        }
    }

    pub fn restore_snapshot(&mut self, snap: PortfolioSnapshot) -> Result<(), String> {
        if snap.position_mode != self.ledger.position_mode {
            return Err("Snapshot position_mode mismatch".to_string());
        }
        self.ledger.cash = snap.cash;
        self.ledger
            .cash_by_ccy
            .insert(self.ledger.currency.clone(), snap.cash);
        self.ledger.bankrupt = snap.bankrupt;
        self.ledger.bankruptcy_deficit = snap.bankruptcy_deficit;
        self.ledger.bankrupt_bar = snap.bankrupt_bar;
        self.ledger.positions = snap.positions;
        self.ledger.recompute_active();
        self.ledger.next_trade_id = self.ledger.next_trade_id.max(snap.next_trade_id);
        self.ledger.next_position_id = self.ledger.next_position_id.max(snap.next_position_id);
        self.ledger.total_fees = snap.total_fees;
        self.ledger.total_tax = snap.total_tax;
        self.ledger.total_spread = snap.total_spread;
        self.ledger.total_impact = snap.total_impact;
        self.ledger.total_funding = snap.total_funding;
        self.ledger.total_swap = snap.total_swap;
        self.ledger.total_borrow = snap.total_borrow;
        self.ledger.total_margin_interest = snap.total_margin_interest;
        self.ledger.total_traded_notional = snap.total_traded_notional;
        if snap.peak_bar_equity.is_finite() && snap.peak_bar_equity > 0.0 {
            self.ledger.peak_bar_equity = snap.peak_bar_equity;
        }
        if snap.intraday_max_dd.is_finite() {
            self.ledger.intraday_max_dd = self.ledger.intraday_max_dd.min(snap.intraday_max_dd);
        }
        if snap.intraday_peak_gross.is_finite() {
            self.ledger.intraday_peak_gross =
                self.ledger.intraday_peak_gross.max(snap.intraday_peak_gross);
        }
        if snap.intraday_peak_net_abs.is_finite() {
            self.ledger.intraday_peak_net_abs = self
                .ledger
                .intraday_peak_net_abs
                .max(snap.intraday_peak_net_abs);
        }
        if snap.intraday_peak_margin.is_finite() {
            self.ledger.intraday_peak_margin = self
                .ledger
                .intraday_peak_margin
                .max(snap.intraday_peak_margin);
        }
        if snap.intraday_peak_maint_margin.is_finite() {
            self.ledger.intraday_peak_maint_margin = self
                .ledger
                .intraday_peak_maint_margin
                .max(snap.intraday_peak_maint_margin);
        }
        self.margin_interest_charged_bar = snap.margin_interest_charged_bar;
        self.margin_interest_charged_session = snap.margin_interest_charged_session;
        for (oid, day, val, tax) in snap.tax_notes {
            self.venue.tax_notes.insert(oid, (day, val, tax));
        }

        self.venue.restore_protective_orders(
            snap.protective_orders,
            snap.next_order_id,
            snap.next_fill_id,
            snap.next_oco_id,
            self.config.lightweight,
        );

        self.next_ca_idx = snap.next_ca_idx;
        self.next_funding_idx = snap.next_funding_idx;
        self.prev_session_id = snap.prev_session_id;
        self.pending_liquidation_syms = snap.pending_liquidation_syms.into_iter().collect();
        Ok(())
    }

    /// Advance pre-test CA / funding / session cursors for continuous WF segment 0.
    pub fn advance_cursors_before(&mut self, data: &BarMatrixData, te_s: usize) {
        if te_s == 0 {
            return;
        }
        let n_syms = data.n_syms;
        for s in 0..n_syms {
            let mut last_pre = None;
            for k in (0..te_s).rev() {
                if data.is_valid(k, s) {
                    last_pre = Some(k);
                    break;
                }
            }
            let pre_bar = last_pre.unwrap_or(te_s - 1);
            self.prev_session_id[s] = data.session_id(pre_bar, s);
            if self.has_ca {
                let cutoff = self.prev_session_id[s];
                let acts = &data.corporate_actions[s];
                let mut idx = self.next_ca_idx[s];
                while idx < acts.len() && acts[idx].ex_session_id <= cutoff {
                    idx += 1;
                }
                self.next_ca_idx[s] = idx;
            }
            if self.has_funding {
                let open_te = data.open_times_ns[te_s];
                let evs = &data.funding_events[s];
                let mut fidx = self.next_funding_idx[s];
                while fidx < evs.len() && evs[fidx].time_ns < open_te {
                    fidx += 1;
                }
                self.next_funding_idx[s] = fidx;
            }
        }
        if self.has_funding {
            let mut next_ns = 1i64 << 62;
            for s in 0..n_syms {
                let fidx = self.next_funding_idx[s];
                if fidx < data.funding_events[s].len() {
                    next_ns = next_ns.min(data.funding_events[s][fidx].time_ns);
                }
            }
            self.next_funding_ns = next_ns;
        }
    }

    // ── Causal FX Helpers ─────────────────────────────────────────────────────

    pub fn apply_fx_event(
        &mut self,
        sym_idx: usize,
        fx_rate: f64,
        tax_fx_rate: Option<f64>,
        margin_fx_rate: Option<f64>,
    ) {
        if sym_idx >= self.fx_cache.len() || !fx_rate.is_finite() || fx_rate <= 0.0 {
            return;
        }
        self.fx_cache[sym_idx] = fx_rate;
        let tfx = tax_fx_rate
            .filter(|v| v.is_finite() && *v > 0.0)
            .unwrap_or(fx_rate);
        self.tax_fx_cache[sym_idx] = tfx;
        let explicit_mfx = margin_fx_rate.filter(|v| v.is_finite() && *v > 0.0);
        if explicit_mfx.is_some() {
            self.has_explicit_margin_fx[sym_idx] = true;
        }
        let px = self.live_last[sym_idx];
        let mfx = self
            .ledger
            .resolve_margin_fx_rate(sym_idx, px, fx_rate, explicit_mfx);
        self.margin_fx_cache[sym_idx] = mfx;
        for &idx in &self.ledger.active_indices {
            if self.ledger.positions[idx].symbol_idx == sym_idx {
                self.ledger.positions[idx].last_valid_fx = fx_rate;
            }
        }
    }

    pub fn fx_rate_at(&self, data: Option<&BarMatrixData>, bar_idx: i64, sym_idx: usize) -> f64 {
        if let Some(d) = data {
            if let Some(ref fx) = d.fx_rates {
                if bar_idx >= 0 && (bar_idx as usize) < d.n_bars {
                    let v = fx[(bar_idx as usize) * d.n_syms + sym_idx];
                    if v.is_finite() && v > 0.0 {
                        return v;
                    }
                }
            }
        } else if sym_idx < self.fx_cache.len() {
            let cached = self.fx_cache[sym_idx];
            if cached.is_finite() && cached > 0.0 {
                return cached;
            }
        }
        if let Some(p) = self.ledger.positions.iter().find(|p| p.symbol_idx == sym_idx) {
            if p.last_valid_fx > 0.0 && p.last_valid_fx.is_finite() {
                return p.last_valid_fx;
            }
        }
        1.0
    }

    pub fn tax_fx_rate_at(
        &self,
        data: Option<&BarMatrixData>,
        bar_idx: i64,
        sym_idx: usize,
    ) -> f64 {
        if let Some(d) = data {
            if let Some(ref tfx) = d.tax_fx_rates {
                if bar_idx >= 0 && (bar_idx as usize) < d.n_bars {
                    let v = tfx[(bar_idx as usize) * d.n_syms + sym_idx];
                    if v.is_finite() && v > 0.0 {
                        return v;
                    }
                }
            }
        } else if sym_idx < self.tax_fx_cache.len() {
            let cached = self.tax_fx_cache[sym_idx];
            if cached.is_finite() && cached > 0.0 {
                return cached;
            }
        }
        self.fx_rate_at(data, bar_idx, sym_idx)
    }

    pub fn margin_fx_rate_at(
        &self,
        data: Option<&BarMatrixData>,
        bar_idx: i64,
        sym_idx: usize,
        price: f64,
    ) -> f64 {
        if data.is_none() && sym_idx < self.margin_fx_cache.len() {
            if self.base_margin_ccy_by_sym[sym_idx]
                && !self.has_explicit_margin_fx[sym_idx]
                && price.is_finite()
                && price > 0.0
            {
                let fx = self.fx_rate_at(None, bar_idx, sym_idx);
                let mfx = price * fx;
                if mfx.is_finite() && mfx > 0.0 {
                    return mfx;
                }
            }
            let cached = self.margin_fx_cache[sym_idx];
            if cached.is_finite() && cached > 0.0 {
                return cached;
            }
        }
        let fx = self.fx_rate_at(data, bar_idx, sym_idx);
        let m_override = data.and_then(|d| {
            d.margin_fx_rates.as_ref().and_then(|arr| {
                if bar_idx >= 0 && (bar_idx as usize) < d.n_bars {
                    let v = arr[(bar_idx as usize) * d.n_syms + sym_idx];
                    (v.is_finite() && v > 0.0).then_some(v)
                } else {
                    None
                }
            })
        });
        self.ledger
            .resolve_margin_fx_rate(sym_idx, price, fx, m_override)
    }

    pub fn refresh_fx_caches(&mut self, data: Option<&BarMatrixData>, bar_idx: i64) {
        if let Some(d) = data {
            if d.fx_rates.is_none()
                && d.tax_fx_rates.is_none()
                && d.margin_fx_rates.is_none()
                && !self.has_cfd_margin_ccy
            {
                return;
            }
        }
        let n = self.ledger.specs.len();
        for s in 0..n {
            let fx = self.fx_rate_at(data, bar_idx, s);
            let tfx = self.tax_fx_rate_at(data, bar_idx, s);
            let px = self.event_quotes[s].last;
            let mfx = self.margin_fx_rate_at(data, bar_idx, s, px);
            self.fx_cache[s] = fx;
            self.tax_fx_cache[s] = tfx;
            self.margin_fx_cache[s] = mfx;
        }
    }

    pub fn current_equity(&self) -> f64 {
        if self.ledger.bankrupt {
            return 0.0;
        }
        if !self.ledger.has_positions {
            return self.ledger.cash.max(0.0);
        }
        self.ledger
            .equity_at(&self.event_quotes, &self.fx_cache)
            .max(0.0)
    }

    pub fn event_price(&self, sym_idx: usize) -> f64 {
        let q = self.event_quotes[sym_idx];
        if q.last.is_finite() && q.last > 0.0 {
            return q.last;
        }
        if let Some(p) = self
            .ledger
            .positions
            .iter()
            .find(|p| p.symbol_idx == sym_idx && p.last_valid_price > 0.0)
        {
            return p.last_valid_price;
        }
        f64::NAN
    }

    // ── Unified Post-Run Finalization & Strict Sink Closing ───────────────────

    fn finish_table_totals_and_sink(&mut self) -> Result<(), String> {
        if let Some(mut sink) = self.parquet_sink.take() {
            for ord in self.venue.drain_terminal_orders() {
                sink.push_order(ord)?;
            }
            for ord in self.venue.drain_remaining_archived_orders() {
                sink.push_order(ord)?;
            }
            self.fills_total = sink.fills_count;
            self.orders_total = sink.orders_count;
            self.trades_total = sink.trades_count;
            self.ledger_total = sink.ledger_count;
            sink.finish()?;
        } else {
            self.fills_total = self.fills.len() as u64;
            self.orders_total = self.venue.all_orders_len() as u64;
            self.trades_total = self.trades.len() as u64;
            self.ledger_total = self.ledger_entries.len() as u64;
        }
        Ok(())
    }

    /// Single unified finalization for BOTH Bar and Tick runs (unfilled orders, open-at-end trades
    /// preserving all dividend/funding/swap/cash-in-lieu fields, warnings, and strict Parquet sink close).
    pub fn finalize_run(
        &mut self,
        data: Option<&BarMatrixData>,
        last_bar: i64,
        end_ns: i64,
    ) -> Result<(), String> {
        if !self.config.lightweight {
            self.venue.archive_remaining_open_orders(false);
            self.flush_terminal_orders_to_sink()?;

            let emit_open_trades = match data {
                Some(_) => last_bar >= 0,
                None => true,
            };
            if emit_open_trades {
                let eff_end_ns = match data {
                    Some(d) if last_bar >= 0 && (last_bar as usize) < d.n_bars => {
                        d.close_times_ns[last_bar as usize]
                    }
                    _ => end_ns,
                };
                let open_positions: Vec<usize> = self
                    .ledger
                    .positions
                    .iter()
                    .enumerate()
                    .filter(|(_, p)| p.qty != 0.0)
                    .map(|(i, _)| i)
                    .collect();
                let intrabar_tick = self.config.intrabar_mode == IntrabarMode::Tick;
                for pidx in open_positions {
                    let s = self.ledger.positions[pidx].symbol_idx;
                    let mark_px = if intrabar_tick && self.has_live_real_quote[s] {
                        PortfolioLedger::safe_mark_price(
                            self.event_quotes[s],
                            &self.ledger.positions[pidx],
                        )
                    } else {
                        match data {
                            Some(d)
                                if last_bar >= 0
                                    && (last_bar as usize) < d.n_bars
                                    && d.is_valid(last_bar as usize, s) =>
                            {
                                d.raw_close_at(last_bar as usize, s)
                            }
                            None => PortfolioLedger::safe_mark_price(
                                self.event_quotes[s],
                                &self.ledger.positions[pidx],
                            ),
                            _ => self.ledger.positions[pidx].last_valid_price,
                        }
                    };
                    let fx = self.fx_rate_at(data, last_bar, s);
                    let tr = self.ledger.build_open_at_end_trade(
                        pidx,
                        mark_px,
                        fx,
                        last_bar,
                        eff_end_ns,
                    );
                    self.record_trade(tr)?;
                }

                if data.is_some() {
                    for p in &self.ledger.positions {
                        if p.qty == 0.0 {
                            continue;
                        }
                        let sym = self.ledger.specs[p.symbol_idx].symbol.clone();
                        if p.stale_trading_days > 0 && p.stale_trading_days < 20 {
                            self.warnings.push(WarningRs {
                                code: "tail_shortfall".to_string(),
                                severity: "warn".to_string(),
                                symbol: Some(sym.clone()),
                                bar: None,
                                time_ms: None,
                                stale_trading_days: Some(p.stale_trading_days),
                                deficit: None,
                                stop_first: None,
                                joint_extremes: None,
                                hedged_ohlc_ambiguity: None,
                                message: format!(
                                    "{sym}: missing {} trailing trading day(s) (<20); marked at last valid close (not treated as delisted).",
                                    p.stale_trading_days
                                ),
                            });
                        } else if p.stale_trading_days >= 20 && !p.interest_halted_warned {
                            self.warnings.push(WarningRs {
                                code: "stale_feed".to_string(),
                                severity: "strong".to_string(),
                                symbol: Some(sym.clone()),
                                bar: None,
                                time_ms: None,
                                stale_trading_days: Some(p.stale_trading_days),
                                deficit: None,
                                stop_first: None,
                                joint_extremes: None,
                                hedged_ohlc_ambiguity: None,
                                message: format!(
                                    "{sym}: stale feed for {} trading days (>=20) with no delisting date; held conservatively at last valid price with no synthetic close.",
                                    p.stale_trading_days
                                ),
                            });
                        }
                    }
                }
            }
        } else {
            self.venue.archive_remaining_open_orders(true);
        }

        if data.is_some() {
            if self.volume_caps {
                self.warnings.push(WarningRs {
                    code: "volume_at_close".to_string(),
                    severity: "info".to_string(),
                    symbol: None,
                    bar: None,
                    time_ms: None,
                    stale_trading_days: None,
                    deficit: None,
                    stop_first: None,
                    joint_extremes: None,
                    hedged_ohlc_ambiguity: None,
                    message: "Participation limits use completed bar volume. Market orders fill at the close."
                        .to_string(),
                });
            }
            if self.venue.assumptions.stop_first > 0 || self.venue.assumptions.joint_extremes > 0 {
                self.warnings.push(WarningRs {
                    code: "adverse_path".to_string(),
                    severity: "info".to_string(),
                    symbol: None,
                    bar: None,
                    time_ms: None,
                    stale_trading_days: None,
                    deficit: None,
                    stop_first: Some(self.venue.assumptions.stop_first),
                    joint_extremes: Some(self.venue.assumptions.joint_extremes),
                    hedged_ohlc_ambiguity: Some(self.venue.assumptions.hedged_ohlc_ambiguity),
                    message: format!(
                        "Adverse prices first. Stops before targets: {}. Joint margin events: {}.",
                        self.venue.assumptions.stop_first, self.venue.assumptions.joint_extremes
                    ),
                });
            }
        }

        self.finish_table_totals_and_sink()
    }
}
