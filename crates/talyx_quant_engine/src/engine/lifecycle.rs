//! Unified corporate actions, MT5 overnight swap, perpetual funding settlement,
//! delisting forced close, and session-close accounting (GFD expiry + stock borrow/margin interest).
use std::collections::{HashMap, HashSet};

use crate::bar_data::BarMatrixData;
use crate::engine::{CallbackDispatch, SimulationCore};
use crate::ledger::{PortfolioLedger, QuoteVal};
use crate::matcher::PricePointMatcher;
use crate::rules::{
    compute_mt5_swap_cash_delta, count_mt5_rollover_days, floor_to_step,
    has_stock_margin_close_hook, rel_tol, round_to_tick, split_qty_step, supports_funding,
    tick_size, TickRoundMode,
};
use crate::types::{
    CapitalModel, CorporateActionRs, IntrabarMode, LedgerEntryRs, MarketKind, OrderRequest,
    OrderSide, OrderType, PositionSide, TimeInForce, WarningRs,
};
use crate::venue::{SimulatedVenue, VenueEvent};

impl SimulationCore {
    pub fn apply_corporate_action(
        &mut self,
        data: Option<&BarMatrixData>,
        sym_idx: usize,
        action: &CorporateActionRs,
        bar_idx: i64,
        ex_time_ns: i64,
    ) -> Result<(), String> {
        let spec = self.ledger.specs[sym_idx].clone();
        let mut r = action.split_ratio;
        let mut d = action.cash_dividend;
        if !(r.is_finite() && r > 0.0) {
            return Err(format!(
                "{} on {}: invalid split_ratio={r}",
                spec.symbol, action.ex_date
            ));
        }
        let df = action.dividend_factor;
        if !(df.is_finite() && df > 0.0) {
            return Err(format!(
                "{} on {}: invalid dividend_factor={df}",
                spec.symbol, action.ex_date
            ));
        }
        let mut prev_close = 0.0;
        if let Some(bm) = data {
            if bar_idx > 0 {
                for k in (0..(bar_idx as usize)).rev() {
                    if bm.is_valid(k, sym_idx) {
                        let cand = bm.raw_close_at(k, sym_idx);
                        if cand.is_finite() && cand > 0.0 {
                            prev_close = cand;
                            break;
                        }
                    }
                }
            }
        } else if self.live_last[sym_idx].is_finite() && self.live_last[sym_idx] > 0.0 {
            prev_close = self.live_last[sym_idx];
        }
        if prev_close <= 0.0 {
            prev_close = self
                .ledger
                .positions
                .iter()
                .find(|p| p.symbol_idx == sym_idx && p.last_valid_price > 0.0)
                .map_or(0.0, |p| p.last_valid_price);
        }
        // E6 factor-only ETF corporate action expansion (pure-tick parity with market_data.py)
        if (r - 1.0).abs() <= 1e-12 && d == 0.0 && (df - 1.0).abs() > 1e-12 {
            if df > 1.0 {
                r = 1.0 / df;
                self.warnings.push(WarningRs {
                    code: "etf_reverse_split".to_string(),
                    severity: "warn".to_string(),
                    symbol: Some(spec.symbol.clone()),
                    bar: (bar_idx >= 0).then_some(bar_idx),
                    time_ms: Some(ex_time_ns / 1_000_000),
                    stale_trading_days: None,
                    deficit: None,
                    stop_first: None,
                    joint_extremes: None,
                    hedged_ohlc_ambiguity: None,
                    message: format!(
                        "{} on {}: factor-only dividend_factor={df:.6} > 1 treated as reverse split ratio={r:.6}.",
                        spec.symbol, action.ex_date
                    ),
                });
            } else if df >= 0.7 {
                if prev_close > 0.0 {
                    d = prev_close * (1.0 - df);
                    self.warnings.push(WarningRs {
                        code: "etf_inferred_dividend".to_string(),
                        severity: "strong".to_string(),
                        symbol: Some(spec.symbol.clone()),
                        bar: (bar_idx >= 0).then_some(bar_idx),
                        time_ms: Some(ex_time_ns / 1_000_000),
                        stale_trading_days: None,
                        deficit: None,
                        stop_first: None,
                        joint_extremes: None,
                        hedged_ohlc_ambiguity: None,
                        message: format!(
                            "{} on {}: factor-only dividend_factor={df:.6} inferred cash_dividend={d:.6} from prev_close={prev_close:.6}.",
                            spec.symbol, action.ex_date
                        ),
                    });
                } else {
                    let has_active_exposure = self
                        .ledger
                        .positions
                        .iter()
                        .any(|p| p.symbol_idx == sym_idx && p.qty != 0.0)
                        || !self.venue.visible_open_orders(Some(sym_idx)).is_empty();
                    if has_active_exposure {
                        return Err(format!(
                            "{} on {}: cannot infer ETF cash dividend from dividend_factor={df:.6} without pre-ex reference price.",
                            spec.symbol, action.ex_date
                        ));
                    }
                    return Ok(());
                }
            } else {
                r = 1.0 / df;
                self.warnings.push(WarningRs {
                    code: "etf_inferred_split".to_string(),
                    severity: "warn".to_string(),
                    symbol: Some(spec.symbol.clone()),
                    bar: (bar_idx >= 0).then_some(bar_idx),
                    time_ms: Some(ex_time_ns / 1_000_000),
                    stale_trading_days: None,
                    deficit: None,
                    stop_first: None,
                    joint_extremes: None,
                    hedged_ohlc_ambiguity: None,
                    message: format!(
                        "{} on {}: factor-only dividend_factor={df:.6} < 0.7 treated as split ratio={r:.6}.",
                        spec.symbol, action.ex_date
                    ),
                });
            }
        }
        let p_ex = if prev_close > 0.0 {
            (prev_close - d) / r
        } else {
            0.0
        };
        if prev_close > 0.0 && p_ex <= 0.0 {
            return Err(format!(
                "{} on {}: ex-price {p_ex} <= 0 (prev_close={prev_close}, d={d}, r={r}).",
                spec.symbol, action.ex_date
            ));
        }
        let price_scale = if prev_close > 0.0 {
            p_ex / prev_close
        } else {
            1.0 / r
        };
        let ex_ns = match data {
            Some(bm) if bar_idx >= 0 && (bar_idx as usize) < bm.n_bars => {
                bm.bar_open_ns(bar_idx as usize, sym_idx)
            }
            _ => ex_time_ns,
        };
        let mult = spec.contract_multiplier;
        let fx_rate = self.fx_cache[sym_idx];
        let cm = self.ledger.capital_models[sym_idx];
        let split_step = split_qty_step(&spec);

        // Collect position IDs (stable even if TICKET mode removes zeroed positions!)
        let matching_pids: Vec<u64> = self
            .ledger
            .positions
            .iter()
            .filter(|p| p.symbol_idx == sym_idx && p.qty != 0.0)
            .map(|p| p.position_id)
            .collect();

        for pid in matching_pids {
            let Some(pidx) = self
                .ledger
                .positions
                .iter()
                .position(|p| p.position_id == pid && p.symbol_idx == sym_idx && p.qty != 0.0)
            else {
                continue;
            };
            let old_qty = self.ledger.positions[pidx].qty;
            let is_long = old_qty > 0.0;
            let abs_old = old_qty.abs();
            let sign = if is_long { 1.0 } else { -1.0 };
            let old_avg_entry = self.ledger.positions[pidx].avg_entry_price;

            if d != 0.0 {
                let div_cash = sign * abs_old * mult * d * fx_rate;
                self.ledger.adjust_cash(div_cash);
                self.ledger.positions[pidx].trade_dividends += div_cash;
                self.record_ledger_entry(LedgerEntryRs {
                    time_ns: ex_ns,
                    bar_idx,
                    symbol_idx: sym_idx,
                    symbol: spec.symbol.clone(),
                    kind: if is_long {
                        "dividend".to_string()
                    } else {
                        "short_dividend".to_string()
                    },
                    amount: div_cash,
                    currency: self.ledger.currency.clone(),
                    rate: d,
                    detail: format!("Dividend {d} x {abs_old} pre-split shares"),
                })?;
            }

            if r != 1.0 {
                let raw_abs = abs_old * r;
                let new_abs = floor_to_step(raw_abs, split_step);
                let frac = (raw_abs - new_abs).max(0.0);
                let frac_tol = rel_tol(raw_abs);
                let has_frac = frac > frac_tol;
                let new_qty = if is_long { new_abs } else { -new_abs };
                {
                    let pos = &mut self.ledger.positions[pidx];
                    pos.qty = new_qty;
                    if is_long {
                        pos.sellable_qty = new_qty;
                    }
                    pos.peak_qty = floor_to_step(pos.peak_qty * r, split_step).max(new_abs);
                }
                if has_frac {
                    let (cash_delta, pnl_cil) = match cm {
                        CapitalModel::MarginWallet => {
                            // MarginWallet holds unrealized PnL only: cash-in-lieu realizes ONLY
                            // PnL on the liquidated fractional unit (NOT full notional proceeds!).
                            let realized =
                                sign * frac * mult * (p_ex - old_avg_entry / r) * fx_rate;
                            (realized, realized)
                        }
                        CapitalModel::StockMargin if !is_long => {
                            // StockMargin short: proportionally release `locked_short_proceeds`
                            // and `cost_basis` for the liquidated fraction so short proceeds are
                            // never trapped and free cash never incurs bogus margin interest.
                            let frac_share = (frac / raw_abs).clamp(0.0, 1.0);
                            let released_locked =
                                self.ledger.positions[pidx].locked_short_proceeds * frac_share;
                            let released_basis =
                                self.ledger.positions[pidx].cost_basis * frac_share;
                            self.ledger.positions[pidx].locked_short_proceeds -= released_locked;
                            self.ledger.positions[pidx].cost_basis -= released_basis;
                            let buyback = frac * mult * p_ex * fx_rate;
                            (released_locked - buyback, released_basis - buyback)
                        }
                        CapitalModel::Cash | CapitalModel::StockMargin => {
                            let proceeds = sign * frac * mult * p_ex * fx_rate;
                            (proceeds, proceeds)
                        }
                    };
                    if cash_delta != 0.0 {
                        self.ledger.adjust_cash(cash_delta);
                    }
                    if pnl_cil != 0.0 {
                        self.ledger.positions[pidx].trade_cash_in_lieu += pnl_cil;
                    }
                    if cash_delta != 0.0 || pnl_cil != 0.0 {
                        self.record_ledger_entry(LedgerEntryRs {
                            time_ns: ex_ns,
                            bar_idx,
                            symbol_idx: sym_idx,
                            symbol: spec.symbol.clone(),
                            kind: if is_long {
                                "cash_in_lieu".to_string()
                            } else {
                                "short_cash_in_lieu".to_string()
                            },
                            amount: cash_delta,
                            currency: self.ledger.currency.clone(),
                            rate: p_ex,
                            detail: format!("Fractional {frac:.6} shares @ P_ex={p_ex:.6}"),
                        })?;
                    }
                }
            }

            {
                let pos = &mut self.ledger.positions[pidx];
                // MarginWallet credits/debits cash dividends directly into `cash`, so scaling
                // `avg_entry_price` by `(prev_close - d) / prev_close` would double-count dividends!
                // Scale MarginWallet `avg_entry_price` strictly by `1.0 / r` (splits only).
                if cm == CapitalModel::MarginWallet {
                    pos.avg_entry_price /= r;
                } else {
                    pos.avg_entry_price *= price_scale;
                }
                pos.excursion_anchor *= price_scale;
                if p_ex > 0.0 {
                    pos.last_valid_price = p_ex;
                }
            }

            if self.ledger.positions[pidx].qty == 0.0 {
                if let Some(tr) = self.ledger.finalize_zero_qty_position(
                    pidx,
                    is_long,
                    abs_old,
                    bar_idx,
                    ex_ns,
                    p_ex,
                    self.config.lightweight,
                ) {
                    self.record_trade(tr)?;
                }
            }
        }

        // Invalidate pre-split/dividend live quote snapshot (including live_bids/live_asks!)
        // so stale pre-CA bid/ask is never reused after ex-date.
        self.has_live_real_quote[sym_idx] = false;
        let reset_px = match data {
            Some(bm)
                if bar_idx >= 0
                    && (bar_idx as usize) < bm.n_bars
                    && bm.is_valid(bar_idx as usize, sym_idx) =>
            {
                let op = bm.raw_open_at(bar_idx as usize, sym_idx);
                if op.is_finite() && op > 0.0 { op } else { p_ex }
            }
            _ => p_ex,
        };
        if reset_px.is_finite() && reset_px > 0.0 {
            self.event_quotes[sym_idx] = QuoteVal::from_single(reset_px);
            self.live_last[sym_idx] = reset_px;
            self.live_bids[sym_idx] = reset_px;
            self.live_asks[sym_idx] = reset_px;
        } else {
            self.live_bids[sym_idx] = f64::NAN;
            self.live_asks[sym_idx] = f64::NAN;
        }

        // Adjust open GTC / queued / bracket / in-flight orders against each order's OWN leg/position_id
        let ex_ord = action.ex_session_id;
        let adj_px = |px: f64| -> f64 {
            if px <= 0.0 {
                return px;
            }
            let cand = if px > d {
                (px - d) / r
            } else {
                px * price_scale
            };
            let tk = tick_size(&spec, cand, ex_ord);
            tk.max(round_to_tick(cand, tk, TickRoundMode::Nearest))
        };
        let ledger = &self.ledger;
        let cancelled = self.venue.adjust_orders_for_corporate_action(
            sym_idx,
            r,
            |o| Self::resolve_pos_qty_for_order(ledger, o),
            &spec,
            adj_px,
            self.config.lightweight,
        );
        for c in cancelled {
            self.push_venue_event(VenueEvent::OrderCancelled(c));
        }
        self.flush_terminal_orders_to_sink()?;

        if self.hooks.on_corporate_action {
            self.pending_callbacks
                .push(CallbackDispatch::OnCorporateAction {
                    symbol: spec.symbol,
                    instrument_id: spec.instrument_id,
                    ex_date: action.ex_date.clone(),
                    split_ratio: r,
                    cash_dividend: d,
                    prev_close,
                    ex_price: p_ex,
                    price_scale,
                    source: action.source.clone(),
                });
        }
        Ok(())
    }

    pub fn apply_mt5_swap_on_session_open(
        &mut self,
        data: Option<&BarMatrixData>,
        sym_idx: usize,
        bar_idx: i64,
        ev_ns: i64,
        prev_sess: i32,
        curr_sess: i32,
    ) -> Result<(), String> {
        let spec = self.ledger.specs[sym_idx].clone();
        if !self.config.swap_enabled || !spec.cfd_swap_enabled || spec.cfd_swap_mode == 0 {
            return Ok(());
        }
        let rollover_days =
            count_mt5_rollover_days(prev_sess, curr_sess, spec.cfd_swap_rollover_3days);
        if rollover_days <= 0 {
            return Ok(());
        }
        let matching_positions: Vec<usize> = self
            .ledger
            .positions
            .iter()
            .enumerate()
            .filter(|(_, p)| p.symbol_idx == sym_idx && p.qty != 0.0)
            .map(|(i, _)| i)
            .collect();
        if matching_positions.is_empty() {
            return Ok(());
        }

        let bar_px = match data {
            Some(d)
                if bar_idx >= 0
                    && (bar_idx as usize) < d.n_bars
                    && d.is_valid(bar_idx as usize, sym_idx) =>
            {
                d.raw_open_at(bar_idx as usize, sym_idx)
            }
            Some(_) => 0.0,
            None => {
                let l = self.live_last[sym_idx];
                if l.is_finite() && l > 0.0 { l } else { 0.0 }
            }
        };
        let fx_rate = self.fx_cache[sym_idx];
        let fx_row = self.fx_cache.clone();
        let (mfx_row, tfx_row) = match data {
            Some(d) if bar_idx >= 0 && (bar_idx as usize) < d.n_bars => {
                let start = (bar_idx as usize) * d.n_syms;
                (
                    d.margin_fx_rates
                        .as_ref()
                        .map(|v| v[start..start + d.n_syms].to_vec()),
                    d.tax_fx_rates
                        .as_ref()
                        .map(|v| v[start..start + d.n_syms].to_vec()),
                )
            }
            _ => (
                Some(self.margin_fx_cache.clone()),
                Some(self.tax_fx_cache.clone()),
            ),
        };

        for pidx in matching_positions {
            let pos_qty = self.ledger.positions[pidx].qty;
            let avg_entry = self.ledger.positions[pidx].avg_entry_price;
            let px = if bar_px.is_finite() && bar_px > 0.0 {
                bar_px
            } else {
                self.ledger.positions[pidx].last_valid_price
            };
            let margin_fx = if spec.cfd_swap_mode == 3 {
                Some(self.margin_fx_rate_at(data, bar_idx, sym_idx, px))
            } else {
                None
            };
            let deposit_fx = if spec.cfd_swap_mode == 4 {
                self.ledger.resolve_deposit_fx_rate(
                    sym_idx,
                    px,
                    &fx_row,
                    mfx_row.as_deref(),
                    tfx_row.as_deref(),
                )
            } else {
                None
            };
            let cash_delta = compute_mt5_swap_cash_delta(
                &spec,
                pos_qty,
                px,
                avg_entry,
                rollover_days,
                fx_rate,
                &self.ledger.currency,
                margin_fx,
                deposit_fx,
            );
            if cash_delta == 0.0 {
                continue;
            }
            self.ledger.adjust_cash(cash_delta);
            let swap_cost = -cash_delta;
            self.ledger.total_swap += swap_cost;
            self.ledger.positions[pidx].trade_swap += swap_cost;
            self.record_ledger_entry(LedgerEntryRs {
                time_ns: ev_ns,
                bar_idx,
                symbol_idx: sym_idx,
                symbol: spec.symbol.clone(),
                kind: "swap".to_string(),
                amount: cash_delta,
                currency: self.ledger.currency.clone(),
                rate: if pos_qty > 0.0 {
                    spec.cfd_swap_long
                } else {
                    spec.cfd_swap_short
                },
                detail: format!("MT5 swap mode={} {}d", spec.cfd_swap_mode, rollover_days),
            })?;
        }
        Ok(())
    }

    /// Unified session-open hook (CN T+1 unlock + MT5 CFD overnight swap; bar CAs applied when `data` is Some).
    pub fn apply_session_open_tick(
        &mut self,
        sym_idx: usize,
        ev_ns: i64,
        curr_sess: i32,
    ) -> Result<(), String> {
        let prev_sess = self.prev_session_id[sym_idx];
        self.prev_session_id[sym_idx] = curr_sess;
        if prev_sess == -1 || curr_sess == prev_sess {
            return Ok(());
        }
        // Unlock T+1 holdings
        for p in &mut self.ledger.positions {
            if p.symbol_idx == sym_idx && p.qty > 0.0 {
                p.sellable_qty = p.qty;
            }
        }
        // MT5 CFD overnight rollover swap
        if self.ledger.specs[sym_idx].market == MarketKind::Mt5Cfd {
            self.apply_mt5_swap_on_session_open(
                None,
                sym_idx,
                self.current_bar,
                ev_ns,
                prev_sess,
                curr_sess,
            )?;
        }
        Ok(())
    }

    /// Settle a single 8h perpetual funding event (pure Tick mode; also shares ledger math with bar mode).
    pub fn apply_single_funding_tick(
        &mut self,
        sym_idx: usize,
        time_ns: i64,
        rate: f64,
        mark_price: f64,
    ) -> Result<(), String> {
        if self.ledger.bankrupt || !self.config.funding_enabled {
            return Ok(());
        }
        if !supports_funding(self.ledger.specs[sym_idx].market) {
            return Ok(());
        }
        let pos_indices: Vec<usize> = self
            .ledger
            .positions
            .iter()
            .enumerate()
            .filter(|(_, p)| p.symbol_idx == sym_idx && p.qty != 0.0)
            .map(|(i, _)| i)
            .collect();
        if pos_indices.is_empty() {
            return Ok(());
        }
        let mark_px = if mark_price.is_finite() && mark_price > 0.0 {
            mark_price
        } else if self.live_mark[sym_idx].is_finite() && self.live_mark[sym_idx] > 0.0 {
            self.live_mark[sym_idx]
        } else if self.live_last[sym_idx].is_finite() && self.live_last[sym_idx] > 0.0 {
            self.live_last[sym_idx]
        } else {
            self.ledger.positions[pos_indices[0]].last_valid_price
        };
        if !mark_px.is_finite() || mark_px <= 0.0 {
            return Err(format!(
                "Missing funding settlement mark for {} at {}.",
                self.ledger.specs[sym_idx].symbol,
                time_ns / 1_000_000
            ));
        }
        let saved_ns = self.event_ns;
        self.event_ns = time_ns;
        let mult = self.ledger.specs[sym_idx].contract_multiplier;
        let sym_name = self.ledger.specs[sym_idx].symbol.clone();
        let fx_rate = self.fx_cache[sym_idx];
        for pidx in pos_indices {
            let q = self.ledger.positions[pidx].qty;
            let cost = q * mult * mark_px * rate * fx_rate;
            self.ledger.adjust_cash(-cost);
            self.ledger.total_funding += cost;
            self.ledger.positions[pidx].trade_funding += cost;
            self.record_ledger_entry(LedgerEntryRs {
                time_ns,
                bar_idx: self.current_bar,
                symbol_idx: sym_idx,
                symbol: sym_name.clone(),
                kind: "funding".to_string(),
                amount: -cost,
                currency: self.ledger.currency.clone(),
                rate,
                detail: format!("mark={mark_px}"),
            })?;
        }
        let mut marks = self.event_quotes.clone();
        marks[sym_idx] = QuoteVal::from_single(mark_px);
        let exec_q = self.event_quotes.clone();
        self.check_margin(None, self.current_bar, &marks, &exec_q, 2, None, None)?;
        self.event_ns = saved_ns;
        Ok(())
    }

    pub(super) fn settle_funding_periodic(
        &mut self,
        data: &BarMatrixData,
        bar_idx: usize,
        up_to_ns: i64,
        inclusive: bool,
    ) -> Result<(), String> {
        let saved_ns = self.event_ns;
        let opened = data.open_times_ns[bar_idx];
        let n_syms = data.n_syms;
        let raw_open_quotes: Vec<QuoteVal> = (0..n_syms)
            .map(|s| QuoteVal::from_single(data.raw_open_at(bar_idx, s)))
            .collect();
        let mut marks: Vec<QuoteVal> = (0..n_syms)
            .map(|s| {
                if self.use_mark_by_sym[s] {
                    if let Some(ref mo) = data.mark_open {
                        return QuoteVal::from_single(mo[bar_idx * n_syms + s]);
                    }
                }
                raw_open_quotes[s]
            })
            .collect();

        while !self.ledger.bankrupt {
            let when = self.next_funding_ns;
            if when > up_to_ns || (!inclusive && when == up_to_ns) {
                break;
            }
            let mut next_time = 1i64 << 62;
            let mut due: Vec<(usize, f64, f64)> = Vec::new();
            for s in 0..n_syms {
                let events = &data.funding_events[s];
                let mut idx = self.next_funding_idx[s];
                while idx < events.len() && events[idx].time_ns == when {
                    let ev = &events[idx];
                    idx += 1;
                    if when < opened && bar_idx == 0 {
                        continue;
                    }
                    let has_pos_s = self
                        .ledger
                        .positions
                        .iter()
                        .any(|p| p.symbol_idx == s && p.qty != 0.0);
                    if has_pos_s {
                        if !ev.mark_price.is_finite() || ev.mark_price <= 0.0 {
                            self.event_ns = saved_ns;
                            return Err(format!(
                                "Missing funding settlement mark for {} at {}.",
                                self.ledger.specs[s].symbol,
                                when / 1_000_000
                            ));
                        }
                        due.push((s, ev.rate, ev.mark_price));
                        marks[s] = QuoteVal::from_single(ev.mark_price);
                    }
                }
                self.next_funding_idx[s] = idx;
                if idx < events.len() {
                    next_time = next_time.min(events[idx].time_ns);
                }
            }
            self.next_funding_ns = next_time;
            self.event_ns = when;
            for &(s, rate, mark_px) in &due {
                let mult = self.ledger.specs[s].contract_multiplier;
                let sym_name = self.ledger.specs[s].symbol.clone();
                let fx_rate = self.fx_cache[s];
                let pos_indices: Vec<usize> = self
                    .ledger
                    .positions
                    .iter()
                    .enumerate()
                    .filter(|(_, p)| p.symbol_idx == s && p.qty != 0.0)
                    .map(|(i, _)| i)
                    .collect();
                for pidx in pos_indices {
                    let q = self.ledger.positions[pidx].qty;
                    let cost = q * mult * mark_px * rate * fx_rate;
                    self.ledger.adjust_cash(-cost);
                    self.ledger.total_funding += cost;
                    self.ledger.positions[pidx].trade_funding += cost;
                    self.record_ledger_entry(LedgerEntryRs {
                        time_ns: when,
                        bar_idx: bar_idx as i64,
                        symbol_idx: s,
                        symbol: sym_name.clone(),
                        kind: "funding".to_string(),
                        amount: -cost,
                        currency: self.ledger.currency.clone(),
                        rate,
                        detail: format!("mark={mark_px}"),
                    })?;
                }
            }
            if !due.is_empty() {
                let exec_q = if when == opened {
                    raw_open_quotes.clone()
                } else if matches!(
                    self.config.intrabar_mode,
                    IntrabarMode::Tick | IntrabarMode::Magnifier
                ) {
                    let mut eq_vec = marks.clone();
                    for s in 0..n_syms {
                        if self.event_quotes[s].last.is_finite() && self.event_quotes[s].last > 0.0
                        {
                            eq_vec[s] = self.event_quotes[s];
                        }
                    }
                    eq_vec
                } else {
                    marks.clone()
                };
                self.check_margin(
                    Some(data),
                    bar_idx as i64,
                    &marks,
                    &exec_q,
                    if when == opened { 1 } else { 2 },
                    None,
                    None,
                )?;
            }
        }
        self.event_ns = saved_ns;
        Ok(())
    }

    pub fn apply_delisting_forced_close(
        &mut self,
        data: Option<&BarMatrixData>,
        bar_idx: i64,
        sym_idx: usize,
        now_ns: i64,
    ) -> Result<(), String> {
        let Some(delist_ns) = self.ledger.specs[sym_idx].delisted_at_ns else {
            return Ok(());
        };
        let active_positions: Vec<(u64, PositionSide, f64, f64)> = self
            .ledger
            .active_indices
            .iter()
            .filter_map(|&i| {
                let p = &self.ledger.positions[i];
                (p.symbol_idx == sym_idx && p.qty != 0.0)
                    .then_some((p.position_id, p.position_side, p.qty, p.last_valid_price))
            })
            .collect();
        for (pid, pside, qty_signed, lvp) in active_positions {
            let exit_px = match data {
                Some(d)
                    if bar_idx >= 0
                        && (bar_idx as usize) < d.n_bars
                        && d.is_valid(bar_idx as usize, sym_idx)
                        && now_ns <= delist_ns =>
                {
                    d.raw_close_at(bar_idx as usize, sym_idx)
                }
                None => {
                    let qpx = self.event_quotes[sym_idx].mark_price_for(qty_signed);
                    if qpx.is_finite() && qpx > 0.0 {
                        qpx
                    } else {
                        lvp
                    }
                }
                _ => lvp,
            };
            if !(exit_px.is_finite() && exit_px > 0.0) {
                continue;
            }
            let side = if qty_signed > 0.0 {
                OrderSide::Sell
            } else {
                OrderSide::Buy
            };
            let oid = self.venue.alloc_order_id();
            let mut req = OrderRequest::new(sym_idx, side, OrderType::Market, qty_signed.abs());
            req.position_side = pside;
            req.position_id = pid;
            req.reduce_only = true;
            req.tag = "exit:delisted".to_string();
            req.is_full_close = true;
            req.is_delisting_exit = true;
            let ord = SimulatedVenue::make_order_from_request(
                oid,
                self.ledger.specs[sym_idx].symbol.clone(),
                &req,
                bar_idx,
                bar_idx,
                now_ns,
                now_ns,
            );
            self.venue
                .push_internal_open_order(ord, self.config.lightweight);
            self.try_fill_order(
                data,
                oid,
                bar_idx,
                exit_px,
                3,
                false,
                false,
                data.is_none() && self.has_live_real_quote[sym_idx],
                None,
            )?;
            self.warnings.push(WarningRs {
                code: "delisted_forced_close".to_string(),
                severity: "warn".to_string(),
                symbol: Some(self.ledger.specs[sym_idx].symbol.clone()),
                bar: (bar_idx >= 0).then_some(bar_idx),
                time_ms: Some(now_ns / 1_000_000),
                stale_trading_days: None,
                deficit: None,
                stop_first: None,
                joint_extremes: None,
                hedged_ohlc_ambiguity: None,
                message: format!(
                    "{}: delisted; position force-closed at last valid close {:.6} (note potential delisting valuation bias).",
                    self.ledger.specs[sym_idx].symbol, exit_px
                ),
            });
        }
        Ok(())
    }

    /// Unified session-close accounting: GFD expiration + stock margin short borrow & margin loan interest.
    pub fn on_session_close_accounting(
        &mut self,
        data: Option<&BarMatrixData>,
        bar_idx: i64,
        close_ns: i64,
        session_id: i32,
        closed_syms: &[usize],
        explicit_interest_days: Option<&HashMap<usize, i32>>,
    ) -> Result<(), String> {
        let closed_set: HashSet<usize> = closed_syms.iter().copied().collect();

        // 1. Expire GFD orders for closed symbols
        if self.venue.has_open_book() {
            let expired = self.venue.expire_matching_open_orders(
                |o| {
                    let s = o.symbol_idx;
                    if !closed_set.contains(&s) || o.tif != TimeInForce::Gfd {
                        return false;
                    }
                    match data {
                        Some(d) => {
                            let b = bar_idx as usize;
                            if !PricePointMatcher::eligible_bar(d, o, b) {
                                return false;
                            }
                            if d.is_valid(b, s) {
                                return true;
                            }
                            let sess = d.session_id(b, s);
                            let mut k = bar_idx - 1;
                            while k >= 0 && d.session_id(k as usize, s) == sess {
                                if d.is_valid(k as usize, s) {
                                    return true;
                                }
                                k -= 1;
                            }
                            false
                        }
                        None => o.created_time_ns <= close_ns,
                    }
                },
                "gfd_session_close",
                self.config.lightweight,
            );
            for exp in expired {
                self.push_venue_event(VenueEvent::OrderStatusLegacy(exp));
            }
            self.flush_terminal_orders_to_sink()?;
        }

        // 2. Stock margin short borrow & margin loan interest
        let margin_closed: Vec<usize> = closed_syms
            .iter()
            .copied()
            .filter(|&s| {
                has_stock_margin_close_hook(self.ledger.specs[s].market)
                    && self.ledger.capital_models[s] == CapitalModel::StockMargin
            })
            .collect();
        if margin_closed.is_empty() || !self.ledger.has_positions {
            return Ok(());
        }

        let interest_days_for = |sym_idx: usize| -> Result<i32, String> {
            if let Some(map) = explicit_interest_days {
                if let Some(&days) = map.get(&sym_idx) {
                    return Ok(days.max(1));
                }
            }
            if let Some(d) = data {
                let b = bar_idx as usize;
                let day = d.session_id(b, sym_idx);
                if let Some(&days) = d.interest_days.get(&day) {
                    return Ok(days);
                }
                for k in (b + 1)..d.n_bars {
                    if d.is_valid(k, sym_idx) {
                        let nxt = d.session_id(k, sym_idx);
                        if nxt > day {
                            return Ok(nxt - day);
                        }
                    }
                }
                return Err(
                    "This historical freeze lacks the metadata required to rerun.".to_string(),
                );
            }
            Ok(1)
        };

        let free_cash = self.ledger.cash;

        for &s in &margin_closed {
            let pos_indices: Vec<usize> = self
                .ledger
                .positions
                .iter()
                .enumerate()
                .filter(|(_, p)| p.symbol_idx == s && p.qty != 0.0)
                .map(|(i, _)| i)
                .collect();
            for pidx in pos_indices {
                let stale = self.ledger.positions[pidx].stale_trading_days;
                if stale >= 20 {
                    self.ledger.positions[pidx].interest_halted = true;
                    if !self.ledger.positions[pidx].interest_halted_warned {
                        self.ledger.positions[pidx].interest_halted_warned = true;
                        let sym = self.ledger.specs[s].symbol.clone();
                        self.warnings.push(WarningRs {
                            code: "stale_feed_interest_halted".to_string(),
                            severity: "warn".to_string(),
                            symbol: Some(sym.clone()),
                            bar: (bar_idx >= 0).then_some(bar_idx),
                            time_ms: None,
                            stale_trading_days: Some(stale),
                            deficit: None,
                            stop_first: None,
                            joint_extremes: None,
                            hedged_ohlc_ambiguity: None,
                            message: format!(
                                "{sym}: no bars for {stale} trading days (>=20); position marked at last valid price and margin/borrow interest accrual halted."
                            ),
                        });
                    }
                    continue;
                }
                let qty = self.ledger.positions[pidx].qty;
                let rate = self.ledger.specs[s].borrow_rate_annual;
                if qty < 0.0 && rate > 0.0 {
                    let px = match data {
                        Some(d) if bar_idx >= 0 && d.is_valid(bar_idx as usize, s) => {
                            d.raw_close_at(bar_idx as usize, s)
                        }
                        None => PortfolioLedger::safe_mark_price(
                            self.event_quotes[s],
                            &self.ledger.positions[pidx],
                        ),
                        _ => self.ledger.positions[pidx].last_valid_price,
                    };
                    let cal_days = interest_days_for(s)?;
                    let borrow_cost = qty.abs()
                        * self.ledger.specs[s].contract_multiplier
                        * px
                        * self.fx_cache[s]
                        * (rate / 365.0)
                        * (cal_days as f64);
                    if borrow_cost > 0.0 {
                        self.ledger.adjust_cash(-borrow_cost);
                        self.ledger.total_borrow += borrow_cost;
                        self.ledger.positions[pidx].trade_borrow += borrow_cost;
                        self.record_ledger_entry(LedgerEntryRs {
                            time_ns: close_ns,
                            bar_idx,
                            symbol_idx: s,
                            symbol: self.ledger.specs[s].symbol.clone(),
                            kind: "borrow".to_string(),
                            amount: -borrow_cost,
                            currency: self.ledger.currency.clone(),
                            rate,
                            detail: format!("Short borrow {cal_days}d @ {:.2}%", rate * 100.0),
                        })?;
                    }
                }
            }
        }

        // Margin loan interest once per calendar/trading day (`daily_day_ids[bar]` in bar mode,
        // `session_id` in tick mode) so staggered multi-calendar closes (e.g. HK + US) charge once!
        let ref_sym = if margin_closed.contains(&0) {
            0
        } else {
            margin_closed[0]
        };
        let already_charged = self.margin_interest_charged_session == session_id;
        if free_cash < 0.0 && !already_charged {
            let mut any_stale_halted = false;
            let mut active_long = 0.0;
            let mut stale_long = 0.0;
            for &idx in &self.ledger.active_indices {
                let p = &self.ledger.positions[idx];
                if p.qty <= 0.0 {
                    continue;
                }
                let s = p.symbol_idx;
                let px = match data {
                    Some(d) if bar_idx >= 0 && d.is_valid(bar_idx as usize, s) => {
                        d.raw_close_at(bar_idx as usize, s)
                    }
                    None => PortfolioLedger::safe_mark_price(self.event_quotes[s], p),
                    _ => p.last_valid_price,
                };
                let nl = p.qty * self.ledger.specs[s].contract_multiplier * px * self.fx_cache[s];
                if p.stale_trading_days >= 20 {
                    any_stale_halted = true;
                    stale_long += nl;
                } else {
                    active_long += nl;
                }
            }
            let total_long = active_long + stale_long;
            let active_share = if any_stale_halted && active_long <= 0.0 {
                0.0
            } else if total_long > 0.0 {
                active_long / total_long
            } else {
                1.0
            };
            let m_rate = self.ledger.specs[ref_sym].margin_interest_rate_annual;
            if active_share > 0.0 && m_rate > 0.0 {
                let cal_days = interest_days_for(ref_sym)?;
                let loan_cost =
                    free_cash.abs() * active_share * (m_rate / 365.0) * (cal_days as f64);
                if loan_cost > 0.0 {
                    self.margin_interest_charged_bar = bar_idx;
                    self.margin_interest_charged_session = session_id;
                    self.ledger.adjust_cash(-loan_cost);
                    self.ledger.total_borrow += loan_cost;
                    self.ledger.total_margin_interest += loan_cost;
                    self.record_ledger_entry(LedgerEntryRs {
                        time_ns: close_ns,
                        bar_idx,
                        symbol_idx: ref_sym,
                        symbol: self.ledger.specs[ref_sym].symbol.clone(),
                        kind: "margin_interest".to_string(),
                        amount: -loan_cost,
                        currency: self.ledger.currency.clone(),
                        rate: m_rate,
                        detail: format!("Margin loan {cal_days}d @ {:.2}%", m_rate * 100.0),
                    })?;
                }
            }
        }
        Ok(())
    }
}
