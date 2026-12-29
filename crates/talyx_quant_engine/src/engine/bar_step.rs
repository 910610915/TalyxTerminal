//! Bar-mode simulation phases (`phase1_open`, `phase2_intraday`, `phase3_close`),
//! OHLC intraday simulation, and Magnifier sub-bar simulation for `SimulationCore`.
use std::collections::HashSet;

use crate::bar_data::BarMatrixData;
use crate::engine::SimulationCore;
use crate::ledger::{PortfolioLedger, QuoteVal};
use crate::matcher::PricePointMatcher;
use crate::rules::supports_funding;
use crate::types::{
    CapitalModel, IntrabarMode, MarketKind, OrderRequest, OrderSide, OrderType, PositionMode,
    PositionSide, TriggerBasis,
};

impl SimulationCore {
    /// True only when cash is non-negative and EVERY active position is a fully-paid cash long
    /// (`CapitalModel::Cash` with `qty > 0.0`), guaranteeing intraday equity can never hit `<= 0`.
    #[inline]
    pub(super) fn all_active_positions_fully_paid_cash_long(&self) -> bool {
        self.ledger.cash >= 0.0
            && self.ledger.active_indices.iter().all(|&idx| {
                let p = &self.ledger.positions[idx];
                p.qty > 0.0 && self.ledger.capital_models[p.symbol_idx] == CapitalModel::Cash
            })
    }

    fn intraday_ohlc(&mut self, data: &BarMatrixData, bar: usize) -> Result<(), String> {
        self.intraday_ohlc_for_symbols(data, bar, None, true)
    }

    fn intraday_ohlc_for_symbols(
        &mut self,
        data: &BarMatrixData,
        bar: usize,
        sym_filter: Option<&[bool]>,
        expire_ioc: bool,
    ) -> Result<(), String> {
        let prev_coarse = self.in_coarse_ohlc;
        self.in_coarse_ohlc = true;
        let res = self.intraday_ohlc_for_symbols_inner(data, bar, sym_filter, expire_ioc);
        self.in_coarse_ohlc = prev_coarse;
        res
    }

    fn intraday_ohlc_for_symbols_inner(
        &mut self,
        data: &BarMatrixData,
        bar: usize,
        sym_filter: Option<&[bool]>,
        expire_ioc: bool,
    ) -> Result<(), String> {
        let mut active: Vec<usize> = self
            .ledger
            .active_indices
            .iter()
            .map(|&i| self.ledger.positions[i].symbol_idx)
            .filter(|&s| sym_filter.is_none_or(|mask| mask[s]))
            .collect();
        let mut has_eligible_orders = false;
        for o in self.venue.open_orders_slice() {
            if sym_filter.is_none_or(|mask| mask[o.symbol_idx])
                && PricePointMatcher::eligible_bar(data, o, bar)
                && data.is_valid(bar, o.symbol_idx)
            {
                active.push(o.symbol_idx);
                has_eligible_orders = true;
            }
        }
        active.sort_unstable();
        active.dedup();
        if active.is_empty() {
            return Ok(());
        }
        if !has_eligible_orders
            && !self.liquidation_possible
            && self.all_active_positions_fully_paid_cash_long()
        {
            for &idx in &self.ledger.active_indices {
                let s = self.ledger.positions[idx].symbol_idx;
                if sym_filter.is_none_or(|mask| mask[s]) && data.is_valid(bar, s) {
                    let lo = data.raw_low_at(bar, s);
                    let hi = data.raw_high_at(bar, s);
                    PortfolioLedger::update_excursion(&mut self.ledger.positions[idx], lo);
                    PortfolioLedger::update_excursion(&mut self.ledger.positions[idx], hi);
                }
            }
            return Ok(());
        }

        let n_syms = data.n_syms;
        let mut directions = vec![0.0; n_syms];
        let mut started_sides = vec![(false, false); n_syms];
        for &s in &active {
            let mut has_long = false;
            let mut has_short = false;
            let mut net = 0.0;
            for &idx in &self.ledger.active_indices {
                let p = &self.ledger.positions[idx];
                if p.symbol_idx == s {
                    net += p.qty;
                    if p.qty > 0.0 {
                        has_long = true;
                    } else if p.qty < 0.0 {
                        has_short = true;
                    }
                }
            }
            started_sides[s] = (has_long, has_short);
            if has_long && has_short {
                self.venue.assumptions.hedged_ohlc_ambiguity += 1;
                if net.abs() <= 1e-12 && data.is_valid(bar, s) {
                    let op = data.raw_open_at(bar, s);
                    let lo = data.raw_low_at(bar, s);
                    let hi = data.raw_high_at(bar, s);
                    directions[s] = if (op - lo).abs() <= (hi - op).abs() {
                        1.0
                    } else {
                        -1.0
                    };
                } else {
                    directions[s] = net;
                }
            } else {
                directions[s] = net;
            }
        }
        for o in self.venue.open_orders_slice() {
            let s = o.symbol_idx;
            if PricePointMatcher::eligible_bar(data, o, bar)
                && data.is_valid(bar, s)
                && directions[s] == 0.0
            {
                directions[s] = if o.order_type == OrderType::Limit {
                    o.side.sign()
                } else {
                    -o.side.sign()
                };
            }
        }

        let build_path = |basis: TriggerBasis| -> Result<Vec<[f64; 4]>, String> {
            let mut vals = vec![[0.0; 4]; n_syms];
            for &s in &active {
                if !data.is_valid(bar, s) {
                    let lvp = self
                        .ledger
                        .positions
                        .iter()
                        .find(|p| p.symbol_idx == s && p.last_valid_price > 0.0)
                        .map_or(0.0, |p| p.last_valid_price);
                    vals[s] = [lvp; 4];
                    continue;
                }
                let (op, lo, hi, cl) = PricePointMatcher::basis_ohlc(self, data, bar, s, basis)?;
                if !(op.is_finite()
                    && lo.is_finite()
                    && hi.is_finite()
                    && cl.is_finite()
                    && op > 0.0
                    && lo > 0.0
                    && hi > 0.0
                    && cl > 0.0)
                {
                    return Err(format!(
                        "{}: invalid reference prices",
                        self.ledger.specs[s].symbol
                    ));
                }
                vals[s] = if directions[s] < 0.0 {
                    [op, hi, lo, cl]
                } else {
                    [op, lo, hi, cl]
                };
            }
            Ok(vals)
        };

        let last_path = build_path(TriggerBasis::Last)?;
        let need_mark = active.iter().any(|&s| self.use_mark_by_sym[s])
            || self
                .venue
                .open_orders_slice()
                .iter()
                .any(|o| o.trigger_basis == TriggerBasis::Mark);
        let mark_path = if need_mark && data.mark_open.is_some() {
            Some(build_path(TriggerBasis::Mark)?)
        } else {
            None
        };
        let need_index = self
            .venue
            .open_orders_slice()
            .iter()
            .any(|o| o.trigger_basis == TriggerBasis::Index);
        let index_path = if need_index && data.index_open.is_some() {
            Some(build_path(TriggerBasis::Index)?)
        } else {
            None
        };

        let mut raw = self.event_quotes.clone();
        for &s in &active {
            raw[s] = QuoteVal::from_single(last_path[s][0]);
        }
        let mut marks = raw.clone();
        if let Some(ref mp) = mark_path {
            for &s in &active {
                if self.use_mark_by_sym[s] {
                    marks[s] = QuoteVal::from_single(mp[s][0]);
                }
            }
        }

        for leg in 0..3 {
            let liquidated = PricePointMatcher::advance_price_segment(
                self,
                data,
                bar,
                &active,
                &last_path,
                mark_path.as_deref(),
                index_path.as_deref(),
                leg,
                false,
                Some(&started_sides),
                None,
                &mut raw,
                &mut marks,
            )?;
            if liquidated {
                return Ok(());
            }
            if !self.ledger.has_positions && !self.venue.has_open_book() {
                break;
            }
        }

        if expire_ioc {
            PricePointMatcher::expire_bar_ioc_orders(self, data, bar)?;
        }
        Ok(())
    }

    fn intraday_magnifier(&mut self, data: &BarMatrixData, bar: usize) -> Result<(), String> {
        let open_ns = data.open_times_ns[bar];
        let close_ns = data.close_times_ns[bar];
        let n_syms = data.n_syms;
        let mut has_sub_for_sym = vec![false; n_syms];
        let mut sub_events: Vec<(i64, usize, crate::bar_data::SubBarRs)> = Vec::new();
        for s in 0..n_syms {
            let sub = &data.magnifier_bars[s];
            if sub.is_empty() {
                continue;
            }
            let start_i = sub.partition_point(|b| b.open_time_ns < open_ns);
            for sb in &sub[start_i..] {
                if sb.open_time_ns >= close_ns {
                    break;
                }
                has_sub_for_sym[s] = true;
                sub_events.push((sb.open_time_ns, s, *sb));
            }
        }
        if sub_events.is_empty() {
            self.settle_mid_bar_funding(data, bar)?;
            self.event_ns = close_ns;
            if self.venue.has_in_flight() {
                self.drain_in_flight_commands(false)?;
            }
            if self.ledger.bankrupt
                || (!self.ledger.has_positions && !self.venue.has_open_book())
            {
                return Ok(());
            }
            return self.intraday_ohlc(data, bar);
        }
        sub_events.sort_by_key(|e| (e.0, e.1));

        let loop_res: Result<bool, String> = (|| {
            for (_, s, sb) in sub_events {
                if self.ledger.bankrupt {
                    break;
                }
                // Interleave mid-bar funding strictly BEFORE sub-bars with `open_time_ns >= funding_ts`
                self.settle_mid_bar_funding_up_to(data, bar, sb.open_time_ns, true)?;
                if self.ledger.bankrupt {
                    break;
                }
                if !self.ledger.has_positions
                    && !self.venue.has_open_book()
                    && !self.venue.has_in_flight()
                {
                    if sb.close.is_finite() && sb.close > 0.0 {
                        self.event_quotes[s] = QuoteVal::from_single(sb.close);
                        self.live_last[s] = sb.close;
                        self.live_bids[s] = sb.close;
                        self.live_asks[s] = sb.close;
                    }
                    if sb.mark_close.is_finite() && sb.mark_close > 0.0 {
                        self.live_mark[s] = sb.mark_close;
                    }
                    if sb.index_close.is_finite() && sb.index_close > 0.0 {
                        self.live_index[s] = sb.index_close;
                    }
                    continue;
                }
                if sb.open.is_finite() && sb.open > 0.0 {
                    self.event_quotes[s] = QuoteVal::from_single(sb.open);
                    self.live_last[s] = sb.open;
                    self.live_bids[s] = sb.open;
                    self.live_asks[s] = sb.open;
                }
                if sb.mark_open.is_finite() && sb.mark_open > 0.0 {
                    self.live_mark[s] = sb.mark_open;
                }
                if sb.index_open.is_finite() && sb.index_open > 0.0 {
                    self.live_index[s] = sb.index_open;
                }
                self.event_ns = sb.open_time_ns;
                if self.venue.has_in_flight() {
                    self.drain_in_flight_commands(false)?;
                }

                let mut has_long = false;
                let mut has_short = false;
                for &idx in &self.ledger.active_indices {
                    let p = &self.ledger.positions[idx];
                    if p.symbol_idx == s {
                        if p.qty > 0.0 {
                            has_long = true;
                        } else if p.qty < 0.0 {
                            has_short = true;
                        }
                    }
                }
                if has_long && has_short {
                    self.venue.assumptions.hedged_ohlc_ambiguity += 1;
                }
                let net_q = self.ledger.net_qty_for_symbol(s);
                let pts = if net_q < 0.0 {
                    [sb.open, sb.high, sb.low, sb.close]
                } else {
                    [sb.open, sb.low, sb.high, sb.close]
                };

                let mut sub_path = vec![[0.0; 4]; n_syms];
                sub_path[s] = pts;

                let is_perp_s = supports_funding(self.ledger.specs[s].market);
                let need_mark_s = is_perp_s
                    && ((self.liquidation_possible && self.use_mark_by_sym[s])
                        || self.venue.has_order_with_basis(s, TriggerBasis::Mark));
                let sub_mark_path = if need_mark_s {
                    if sb.mark_open.is_finite()
                        && sb.mark_low.is_finite()
                        && sb.mark_high.is_finite()
                        && sb.mark_close.is_finite()
                        && sb.mark_open > 0.0
                        && sb.mark_low > 0.0
                        && sb.mark_high > 0.0
                        && sb.mark_close > 0.0
                    {
                        let mut mp = vec![[0.0; 4]; n_syms];
                        mp[s] = if net_q < 0.0 {
                            [sb.mark_open, sb.mark_high, sb.mark_low, sb.mark_close]
                        } else {
                            [sb.mark_open, sb.mark_low, sb.mark_high, sb.mark_close]
                        };
                        Some(mp)
                    } else {
                        return Err(format!(
                            "{}: missing real sub-bar mark prices for magnifier mode; switch stopTrigger to 'last' or use intrabar='tick'",
                            self.ledger.specs[s].symbol
                        ));
                    }
                } else {
                    None
                };

                let need_index_s =
                    is_perp_s && self.venue.has_order_with_basis(s, TriggerBasis::Index);
                let sub_index_path = if need_index_s {
                    if sb.index_open.is_finite()
                        && sb.index_low.is_finite()
                        && sb.index_high.is_finite()
                        && sb.index_close.is_finite()
                        && sb.index_open > 0.0
                        && sb.index_low > 0.0
                        && sb.index_high > 0.0
                        && sb.index_close > 0.0
                    {
                        let mut ip = vec![[0.0; 4]; n_syms];
                        ip[s] = if net_q < 0.0 {
                            [sb.index_open, sb.index_high, sb.index_low, sb.index_close]
                        } else {
                            [sb.index_open, sb.index_low, sb.index_high, sb.index_close]
                        };
                        Some(ip)
                    } else {
                        return Err(format!(
                            "{}: missing real sub-bar index prices for magnifier mode; switch stopTrigger to 'last' or use intrabar='tick'",
                            self.ledger.specs[s].symbol
                        ));
                    }
                } else {
                    None
                };

                let mut raw = self.event_quotes.clone();
                let mut marks = raw.clone();
                for k in 0..n_syms {
                    if self.use_mark_by_sym[k]
                        && self.live_mark[k].is_finite()
                        && self.live_mark[k] > 0.0
                    {
                        marks[k] = QuoteVal::from_single(self.live_mark[k]);
                    }
                }
                if let Some(ref mp) = sub_mark_path {
                    if self.use_mark_by_sym[s] {
                        marks[s] = QuoteVal::from_single(mp[s][0]);
                    }
                }

                self.magnifier_vol_avail = Some(sb.volume);
                self.magnifier_vol_used = 0.0;
                let mut sub_filled: HashSet<u64> = HashSet::new();

                for leg in 0..3 {
                    if self.ledger.bankrupt {
                        break;
                    }
                    self.event_ns = if leg == 0 {
                        sb.open_time_ns
                    } else {
                        sb.close_time_ns
                    };
                    if leg == 1 && self.venue.has_in_flight() {
                        self.drain_in_flight_commands_for_symbol(s, false)?;
                    }
                    let liquidated = PricePointMatcher::advance_price_segment(
                        self,
                        data,
                        bar,
                        &[s],
                        &sub_path,
                        sub_mark_path.as_deref(),
                        sub_index_path.as_deref(),
                        leg,
                        true,
                        None,
                        Some(&mut sub_filled),
                        &mut raw,
                        &mut marks,
                    )?;
                    if liquidated {
                        return Ok(true);
                    }
                }
                if sb.close.is_finite() && sb.close > 0.0 {
                    self.event_quotes[s] = QuoteVal::from_single(sb.close);
                    self.live_last[s] = sb.close;
                    self.live_bids[s] = sb.close;
                    self.live_asks[s] = sb.close;
                }
                if sb.mark_close.is_finite() && sb.mark_close > 0.0 {
                    self.live_mark[s] = sb.mark_close;
                }
                if sb.index_close.is_finite() && sb.index_close > 0.0 {
                    self.live_index[s] = sb.index_close;
                }
            }
            Ok(false)
        })();
        self.magnifier_vol_avail = None;
        self.magnifier_vol_used = 0.0;
        let liquidated = loop_res?;
        if liquidated {
            return Ok(());
        }
        // Settle any remaining mid-bar funding events strictly `< close_ns`
        if !self.ledger.bankrupt {
            self.settle_mid_bar_funding(data, bar)?;
        }
        // Multi-symbol completeness: symbols lacking magnifier sub-bars on this bar fall back
        // to OHLC intraday matching instead of silently skipping resting orders / margin / excursions!
        if !self.ledger.bankrupt && has_sub_for_sym.iter().any(|&h| !h) {
            let missing_mask: Vec<bool> = has_sub_for_sym.iter().map(|&h| !h).collect();
            self.intraday_ohlc_for_symbols(data, bar, Some(&missing_mask), false)?;
        }
        if !self.ledger.bankrupt {
            PricePointMatcher::expire_bar_ioc_orders(self, data, bar)?;
        }
        self.event_ns = close_ns;
        Ok(())
    }

    pub fn phase1_open(&mut self, data: &BarMatrixData, bar: usize) -> Result<(), String> {
        let n_syms = data.n_syms;
        let intrabar_tick = self.config.intrabar_mode == IntrabarMode::Tick;
        for s in 0..n_syms {
            let op = data.raw_open_at(bar, s);
            if !intrabar_tick || !self.has_live_real_quote[s] {
                self.event_quotes[s] = QuoteVal::from_single(op);
                self.live_last[s] = op;
                self.live_bids[s] = op;
                self.live_asks[s] = op;
            }
            if let Some(ref mo) = data.mark_open {
                let m = mo[bar * n_syms + s];
                if m.is_finite() && m > 0.0 {
                    self.live_mark[s] = m;
                }
            }
            if let Some(ref io) = data.index_open {
                let ix = io[bar * n_syms + s];
                if ix.is_finite() && ix > 0.0 {
                    self.live_index[s] = ix;
                }
            }
        }
        self.event_ns = data.open_times_ns[bar];
        self.refresh_fx_caches(Some(data), bar as i64);
        if self.volume_caps {
            self.venue.volume_used.clear();
        }

        // 1a. Session boundary detection & session-open rules
        if !data.all_valid || self.has_ca || self.has_t_plus_1 || self.has_swap {
            let mut changed_pairs: Vec<(usize, i32, i32)> = Vec::new();
            for s in 0..n_syms {
                let curr_sess = data.session_id(bar, s);
                let prev_sess = self.prev_session_id[s];
                let valid = data.is_valid(bar, s);
                if data.is_multi_calendar && !valid {
                    continue;
                }
                if prev_sess == -1 {
                    if self.has_ca {
                        let actions = &data.corporate_actions[s];
                        let mut idx = self.next_ca_idx[s];
                        while idx < actions.len() && actions[idx].ex_session_id <= curr_sess {
                            idx += 1;
                        }
                        self.next_ca_idx[s] = idx;
                    }
                    self.prev_session_id[s] = curr_sess;
                    if valid {
                        for p in &mut self.ledger.positions {
                            if p.symbol_idx == s {
                                p.stale_trading_days = 0;
                                p.interest_halted = false;
                            }
                        }
                    }
                    continue;
                }
                if curr_sess != prev_sess {
                    for p in &mut self.ledger.positions {
                        if p.symbol_idx == s {
                            if valid {
                                p.stale_trading_days = 0;
                                p.interest_halted = false;
                            } else {
                                p.stale_trading_days += 1;
                            }
                        }
                    }
                    changed_pairs.push((s, prev_sess, curr_sess));
                    self.prev_session_id[s] = curr_sess;
                } else if valid {
                    for p in &mut self.ledger.positions {
                        if p.symbol_idx == s {
                            p.stale_trading_days = 0;
                            p.interest_halted = false;
                        }
                    }
                }
            }

            for (s, prev_sess, curr_sess) in changed_pairs {
                // Unlock T+1 holdings
                for p in &mut self.ledger.positions {
                    if p.symbol_idx == s && p.qty > 0.0 {
                        p.sellable_qty = p.qty;
                    }
                }
                // Apply corporate actions
                let n_act = data.corporate_actions[s].len();
                while self.next_ca_idx[s] < n_act
                    && data.corporate_actions[s][self.next_ca_idx[s]].ex_session_id <= curr_sess
                {
                    let idx = self.next_ca_idx[s];
                    self.next_ca_idx[s] = idx + 1;
                    let act = data.corporate_actions[s][idx].clone();
                    let ex_ns = data.bar_open_ns(bar, s);
                    self.apply_corporate_action(Some(data), s, &act, bar as i64, ex_ns)?;
                }
                // MT5 CFD overnight rollover swap
                if self.ledger.specs[s].market == MarketKind::Mt5Cfd {
                    let ev_ns = data.bar_open_ns(bar, s);
                    self.apply_mt5_swap_on_session_open(
                        Some(data),
                        s,
                        bar as i64,
                        ev_ns,
                        prev_sess,
                        curr_sess,
                    )?;
                }
            }
        }

        // 1a-0. Deferred staggered-calendar liquidations
        if !self.pending_liquidation_syms.is_empty() {
            let mut ready: Vec<(usize, f64)> = Vec::new();
            let pending: Vec<usize> = self.pending_liquidation_syms.iter().copied().collect();
            for s in pending {
                let has_any = self
                    .ledger
                    .positions
                    .iter()
                    .any(|p| p.symbol_idx == s && p.qty != 0.0);
                if !has_any {
                    self.pending_liquidation_syms.remove(&s);
                    continue;
                }
                if data.is_valid(bar, s) {
                    ready.push((s, data.raw_open_at(bar, s)));
                }
            }
            if !ready.is_empty() {
                self.close_all_for_liquidation(Some(data), bar as i64, &ready, 1, None, true)?;
                for &(s, _) in &ready {
                    let has_any = self
                        .ledger
                        .positions
                        .iter()
                        .any(|p| p.symbol_idx == s && p.qty != 0.0);
                    if !has_any {
                        self.pending_liquidation_syms.remove(&s);
                    }
                }
                let eq_now = self.ledger.equity_at(&self.event_quotes, &self.fx_cache);
                if self.pending_liquidation_syms.is_empty() {
                    if eq_now <= 0.0 || (!self.ledger.has_positions && self.ledger.cash <= 0.0) {
                        let deficit = if !self.ledger.has_positions {
                            self.ledger.cash
                        } else {
                            eq_now
                        };
                        self.trigger_bankruptcy(Some(data), bar as i64, deficit, 1)?;
                    }
                } else if eq_now <= 0.0 {
                    self.trigger_bankruptcy(Some(data), bar as i64, eq_now, 1)?;
                }
            }
        }

        // 1a-bis. Opening-boundary funding (inclusive)
        if self.has_funding && data.open_times_ns[bar] >= self.next_funding_ns {
            self.settle_funding_periodic(data, bar, data.open_times_ns[bar], true)?;
        }

        if self.ledger.bankrupt {
            return Ok(());
        }

        // 1b. Opening margin / bankruptcy check
        if self.ledger.has_positions
            && (self.liquidation_possible || !self.all_active_positions_fully_paid_cash_long())
        {
            let raw_open_q = self.event_quotes.clone();
            if let Some(ref mo) = data.mark_open {
                let mark_open_q: Vec<QuoteVal> = (0..n_syms)
                    .map(|s| {
                        if self.use_mark_by_sym[s] {
                            QuoteVal::from_single(mo[bar * n_syms + s])
                        } else {
                            raw_open_q[s]
                        }
                    })
                    .collect();
                self.check_margin(
                    Some(data),
                    bar as i64,
                    &mark_open_q,
                    &raw_open_q,
                    1,
                    None,
                    None,
                )?;
            } else {
                self.check_margin(
                    Some(data),
                    bar as i64,
                    &raw_open_q,
                    &raw_open_q,
                    1,
                    None,
                    None,
                )?;
            }
        }

        if !intrabar_tick {
            if self.venue.has_in_flight() {
                self.drain_in_flight_commands(true)?;
            }
            if self.venue.has_open_book() {
                PricePointMatcher::match_opening_bar(self, data, bar)?;
            }
            if self.venue.has_queued_open() {
                PricePointMatcher::match_queued_bar(self, data, bar, 1)?;
            }
        }
        Ok(())
    }

    pub fn settle_mid_bar_funding_up_to(
        &mut self,
        data: &BarMatrixData,
        bar: usize,
        up_to_ns: i64,
        inclusive: bool,
    ) -> Result<(), String> {
        let close_ns = data.close_times_ns[bar];
        let cap_ns = up_to_ns.min(close_ns);
        let eff_inclusive = inclusive && up_to_ns < close_ns;
        if self.has_funding
            && (self.next_funding_ns < cap_ns
                || (eff_inclusive && self.next_funding_ns == cap_ns))
        {
            self.settle_funding_periodic(data, bar, cap_ns, eff_inclusive)?;
        }
        Ok(())
    }

    pub fn settle_mid_bar_funding(
        &mut self,
        data: &BarMatrixData,
        bar: usize,
    ) -> Result<(), String> {
        let close_ns = data.close_times_ns[bar];
        if self.has_funding && close_ns > self.next_funding_ns {
            self.settle_funding_periodic(data, bar, close_ns, false)?;
        }
        Ok(())
    }

    pub fn phase2_intraday(&mut self, data: &BarMatrixData, bar: usize) -> Result<(), String> {
        if self.config.intrabar_mode == IntrabarMode::Magnifier
            && data.magnifier_bars.iter().any(|v| !v.is_empty())
        {
            return self.intraday_magnifier(data, bar);
        }
        self.settle_mid_bar_funding(data, bar)?;
        let close_ns = data.close_times_ns[bar];
        self.event_ns = close_ns;
        if self.ledger.bankrupt
            || (!self.ledger.has_positions && !self.venue.has_open_book())
        {
            return Ok(());
        }

        if !self.venue.has_open_book()
            && !self.liquidation_possible
            && self.all_active_positions_fully_paid_cash_long()
        {
            if !self.config.lightweight {
                for &idx in &self.ledger.active_indices {
                    let s = self.ledger.positions[idx].symbol_idx;
                    if data.is_valid(bar, s) {
                        let lo = data.raw_low_at(bar, s);
                        let hi = data.raw_high_at(bar, s);
                        PortfolioLedger::update_excursion(&mut self.ledger.positions[idx], lo);
                        PortfolioLedger::update_excursion(&mut self.ledger.positions[idx], hi);
                    }
                }
            }
            return Ok(());
        }

        if !self.venue.has_open_book()
            && data.n_syms == 1
            && data.is_valid(bar, 0)
            && self.ledger.position_mode == PositionMode::Net
        {
            let lo = data.raw_low_at(bar, 0);
            let hi = data.raw_high_at(bar, 0);
            let op = data.raw_open_at(bar, 0);
            let qty = self.ledger.positions[0].qty;
            let worst = [QuoteVal::from_single(if qty > 0.0 { lo } else { hi })];
            let prev_raw = [QuoteVal::from_single(op)];
            let (valuation, prev_val) = if self.use_mark_by_sym[0] {
                if let (Some(m_low), Some(m_high), Some(m_open)) = (
                    data.mark_low.as_ref(),
                    data.mark_high.as_ref(),
                    data.mark_open.as_ref(),
                ) {
                    let m_worst = if qty > 0.0 { m_low[bar] } else { m_high[bar] };
                    let m_op = m_open[bar];
                    (
                        [QuoteVal::from_single(m_worst)],
                        [QuoteVal::from_single(m_op)],
                    )
                } else {
                    (worst, prev_raw)
                }
            } else {
                (worst, prev_raw)
            };
            if !self.check_margin(
                Some(data),
                bar as i64,
                &valuation,
                &worst,
                2,
                Some(&prev_val),
                Some(&prev_raw),
            )? && !self.config.lightweight
            {
                PortfolioLedger::update_excursion(&mut self.ledger.positions[0], lo);
                PortfolioLedger::update_excursion(&mut self.ledger.positions[0], hi);
            }
            return Ok(());
        }
        self.intraday_ohlc(data, bar)
    }

    pub fn phase3_close(&mut self, data: &BarMatrixData, bar: usize) -> Result<f64, String> {
        let n_syms = data.n_syms;
        if self.ledger.bankrupt {
            return Ok(0.0);
        }
        let intrabar_tick = self.config.intrabar_mode == IntrabarMode::Tick;
        for s in 0..n_syms {
            let cl = data.raw_close_at(bar, s);
            if !intrabar_tick || !self.has_live_real_quote[s] {
                self.event_quotes[s] = QuoteVal::from_single(cl);
                self.live_last[s] = cl;
                self.live_bids[s] = cl;
                self.live_asks[s] = cl;
            }
            if let Some(ref mc) = data.mark_close {
                let m = mc[bar * n_syms + s];
                if m.is_finite() && m > 0.0 {
                    self.live_mark[s] = m;
                }
            }
            if let Some(ref ic) = data.index_close {
                let ix = ic[bar * n_syms + s];
                if ix.is_finite() && ix > 0.0 {
                    self.live_index[s] = ix;
                }
            }
        }
        self.event_ns = data.close_times_ns[bar];
        self.refresh_fx_caches(Some(data), bar as i64);

        if intrabar_tick && self.venue.has_open_book() {
            PricePointMatcher::expire_bar_ioc_orders(self, data, bar)?;
        }
        if self.venue.has_in_flight() {
            self.drain_in_flight_commands(!intrabar_tick)?;
        }
        if self.venue.has_queued_close() || (!intrabar_tick && self.volume_caps) {
            PricePointMatcher::match_queued_bar(self, data, bar, 3)?;
        }

        // Retry deferred liquidations (e.g. limit-down opened off limit by close)
        if !self.pending_liquidation_syms.is_empty() && !self.ledger.bankrupt {
            let mut ready_close: Vec<(usize, f64)> = Vec::new();
            let pending: Vec<usize> = self.pending_liquidation_syms.iter().copied().collect();
            for s in pending {
                let has_any = self
                    .ledger
                    .positions
                    .iter()
                    .any(|p| p.symbol_idx == s && p.qty != 0.0);
                if !has_any {
                    self.pending_liquidation_syms.remove(&s);
                    continue;
                }
                if data.is_valid(bar, s) {
                    ready_close.push((s, data.raw_close_at(bar, s)));
                }
            }
            if !ready_close.is_empty() {
                self.close_all_for_liquidation(
                    Some(data),
                    bar as i64,
                    &ready_close,
                    3,
                    None,
                    true,
                )?;
                for &(s, _) in &ready_close {
                    let has_any = self
                        .ledger
                        .positions
                        .iter()
                        .any(|p| p.symbol_idx == s && p.qty != 0.0);
                    if !has_any {
                        self.pending_liquidation_syms.remove(&s);
                    }
                }
            }
        }

        // 3c. Delisting forced close
        if self.has_delistings && self.ledger.has_positions {
            let open_ns_t = data.open_times_ns[bar];
            let close_ns_t = data.close_times_ns[bar];
            let syms_due: Vec<usize> = (0..n_syms)
                .filter(|&s| {
                    self.ledger.specs[s]
                        .delisted_at_ns
                        .is_some_and(|dl| open_ns_t >= dl || close_ns_t >= dl)
                })
                .collect();
            for s in syms_due {
                self.apply_delisting_forced_close(Some(data), bar as i64, s, close_ns_t)?;
            }
        }

        // Update last_valid_price & last_valid_fx for active positions
        if self.ledger.has_positions {
            for &idx in &self.ledger.active_indices {
                let s = self.ledger.positions[idx].symbol_idx;
                if intrabar_tick && self.has_live_real_quote[s] {
                    let pos = &mut self.ledger.positions[idx];
                    let qpx = self.event_quotes[s].mark_price_for(pos.qty);
                    if qpx.is_finite() && qpx > 0.0 {
                        pos.last_valid_price = qpx;
                        pos.last_valid_bar = bar as i64;
                        pos.last_valid_fx = self.fx_cache[s];
                    }
                } else if data.is_valid(bar, s) {
                    let pos = &mut self.ledger.positions[idx];
                    pos.last_valid_price = data.raw_close_at(bar, s);
                    pos.last_valid_bar = bar as i64;
                    pos.last_valid_fx = self.fx_cache[s];
                }
            }
        }

        // Optional exit_at_end on last bar
        if self.config.exit_at_end && bar + 1 == data.n_bars {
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
                let side = if q > 0.0 {
                    OrderSide::Sell
                } else {
                    OrderSide::Buy
                };
                let mut req = OrderRequest::new(s, side, OrderType::Market, q.abs());
                req.reduce_only = true;
                req.position_side = pside;
                req.position_id = pid;
                req.tag = "exit:handoff".to_string();
                req.is_full_close = true;
                req.allow_same_bar_phase2 = true;
                req.immediate_direct = true;
                if let Some(ord) = self.submit_order_from_strategy(Some(data), req)? {
                    if intrabar_tick && self.has_live_real_quote[s] {
                        let live_px = self.event_quotes[s].mark_price_for(q);
                        if live_px.is_finite() && live_px > 0.0 {
                            self.try_fill_order(
                                Some(data),
                                ord.order_id,
                                bar as i64,
                                live_px,
                                3,
                                false,
                                false,
                                true,
                                None,
                            )?;
                        }
                    } else if data.is_valid(bar, s) {
                        self.try_fill_order(
                            Some(data),
                            ord.order_id,
                            bar as i64,
                            data.raw_close_at(bar, s),
                            3,
                            false,
                            false,
                            false,
                            None,
                        )?;
                    }
                }
                let still_open = self
                    .ledger
                    .positions
                    .iter()
                    .any(|p| p.position_id == pid && p.qty != 0.0);
                if still_open {
                    return Err(format!(
                        "{}: cannot close position at walk-forward handoff",
                        self.ledger.specs[s].symbol
                    ));
                }
            }
        }

        // Session-end hooks: GFD expiration & stock margin borrow/margin interest
        if self.venue.has_open_orders || (self.needs_interest_close && self.ledger.has_positions) {
            let mut closed_syms: Vec<usize> = Vec::new();
            if !data.is_multi_calendar {
                if data.session_ends[bar] {
                    closed_syms.extend(0..n_syms);
                }
            } else {
                for s in 0..n_syms {
                    if data.sym_session_ends[bar * n_syms + s] {
                        closed_syms.push(s);
                    }
                }
            }
            if !closed_syms.is_empty() {
                self.on_session_close_accounting(
                    Some(data),
                    bar as i64,
                    data.close_times_ns[bar],
                    data.daily_day_ids[bar],
                    &closed_syms,
                    None,
                )?;
            }
        }

        // 3e. Bar-end equity & intraday peak tracking
        let raw_eq = if self.ledger.has_positions {
            if data.all_valid {
                self.ledger.equity_at(&self.event_quotes, &self.fx_cache)
            } else {
                let mut q = vec![QuoteVal::from_single(0.0); n_syms];
                for s in 0..n_syms {
                    if intrabar_tick && self.has_live_real_quote[s] {
                        q[s] = self.event_quotes[s];
                    } else {
                        let px = if data.is_valid(bar, s) {
                            data.raw_close_at(bar, s)
                        } else {
                            0.0
                        };
                        q[s] = QuoteVal::from_single(px);
                    }
                }
                self.ledger.equity_at(&q, &self.fx_cache)
            }
        } else {
            self.ledger.cash
        };
        if raw_eq <= 0.0 {
            self.trigger_bankruptcy(Some(data), bar as i64, raw_eq, 3)?;
            return Ok(0.0);
        }
        if self.config.lightweight {
            self.ledger.update_intraday_peaks_light(raw_eq);
        } else {
            self.ledger.update_intraday_peaks(
                raw_eq,
                &self.event_quotes,
                &self.fx_cache,
                &self.margin_fx_cache,
                self.liquidation_possible,
            );
        }
        Ok(raw_eq)
    }
}
