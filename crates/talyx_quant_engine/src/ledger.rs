//! Component 3: `PortfolioLedger` — unified `position_id` accounting supporting `NET`,
//! `DUAL_SIDE`, and `TICKET`, Bid/Ask real-quote valuation & liquidation, hedged margin,
//! causal multi-currency FX cursor, O(1) intraday risk peaks, and WF snapshot/restore.
use std::collections::HashMap;

use crate::rules::{
    capital_model_for, is_t_plus_1, mt5_hedged_initial_margin_amount,
    mt5_hedged_maintenance_margin_amount, norm_ccy, position_initial_margin_amount,
    position_maintenance_margin_amount, rel_tol, validate_position_mode,
};
use crate::types::{
    CapitalModel, InstrumentSpecRs, MarketKind, OrderRs, OrderSide, OrderType, PositionMode,
    PositionRs, PositionSide, TradeRecordRs, DAY_NS,
};

/// Valuation price source for a symbol (either single bar/trade price or live Bid/Ask pair).
#[derive(Clone, Copy, Debug)]
pub struct QuoteVal {
    pub bid: f64,
    pub ask: f64,
    pub last: f64,
    pub is_real_quote: bool,
}

impl QuoteVal {
    #[inline]
    pub fn from_single(px: f64) -> Self {
        Self {
            bid: px,
            ask: px,
            last: px,
            is_real_quote: false,
        }
    }

    #[inline]
    pub fn from_quote(bid: f64, ask: f64) -> Self {
        Self {
            bid,
            ask,
            last: 0.5 * (bid + ask),
            is_real_quote: true,
        }
    }

    /// Position mark-to-market & liquidation valuation price:
    /// Real quotes value LONG at Bid and SHORT at Ask (preventing wide spreads from hiding liquidation).
    #[inline]
    pub fn mark_price_for(&self, qty: f64) -> f64 {
        if self.is_real_quote {
            if qty >= 0.0 {
                self.bid
            } else {
                self.ask
            }
        } else {
            self.last
        }
    }
}

/// Core portfolio accounting ledger unified on `position_id`.
pub struct PortfolioLedger {
    pub specs: Vec<InstrumentSpecRs>,
    pub capital_models: Vec<CapitalModel>,
    pub position_mode: PositionMode,
    pub hedged_margin_gross: bool,
    pub currency: String,
    pub initial_capital: f64,
    pub cash: f64,
    pub cash_by_ccy: HashMap<String, f64>,
    pub bankrupt: bool,
    pub bankruptcy_deficit: f64,
    pub bankrupt_bar: Option<i64>,

    /// All positions keyed by `position_id`.
    /// - In `NET` mode, each symbol `s` has a permanent slot with `position_id = (s + 1) as u64`.
    /// - In `DUAL_SIDE` mode, each symbol `s` has two slots: Long `id = 2*s + 1`, Short `id = 2*s + 2`.
    /// - In `TICKET` mode, every new opening fill allocates a fresh `position_id`.
    pub positions: Vec<PositionRs>,
    pub next_position_id: u64,
    pub next_trade_id: u64,

    // Fast active indices
    pub active_indices: Vec<usize>,
    pub has_positions: bool,

    // Cost accumulators (account currency)
    pub total_fees: f64,
    pub total_tax: f64,
    pub total_spread: f64,
    pub total_impact: f64,
    pub total_funding: f64,
    pub total_swap: f64,
    pub total_borrow: f64,
    pub total_margin_interest: f64,
    pub total_traded_notional: f64,
    pub closed_pnls: Vec<f64>,

    // O(1) intraday risk peak trackers
    pub peak_bar_equity: f64,
    pub intraday_max_dd: f64,
    pub intraday_peak_gross: f64,
    pub intraday_peak_net_abs: f64,
    pub intraday_peak_margin: f64,
    pub intraday_peak_maint_margin: f64,
}

impl PortfolioLedger {
    pub fn new(
        specs: Vec<InstrumentSpecRs>,
        initial_capital: f64,
        currency: String,
        shorting_allowed: bool,
        position_mode: PositionMode,
        hedged_margin_gross: bool,
    ) -> Result<Self, String> {
        for sp in &specs {
            validate_position_mode(sp.market, position_mode)?;
        }
        let capital_models: Vec<CapitalModel> = specs
            .iter()
            .map(|sp| capital_model_for(sp, shorting_allowed))
            .collect();

        let mut positions = Vec::new();
        let next_position_id = match position_mode {
            PositionMode::Net => {
                for (s, sp) in specs.iter().enumerate() {
                    positions.push(PositionRs::new(
                        (s + 1) as u64,
                        s,
                        sp.symbol.clone(),
                        PositionSide::Net,
                    ));
                }
                (specs.len() + 1) as u64
            }
            PositionMode::DualSide => {
                for (s, sp) in specs.iter().enumerate() {
                    positions.push(PositionRs::new(
                        (2 * s + 1) as u64,
                        s,
                        sp.symbol.clone(),
                        PositionSide::Long,
                    ));
                    positions.push(PositionRs::new(
                        (2 * s + 2) as u64,
                        s,
                        sp.symbol.clone(),
                        PositionSide::Short,
                    ));
                }
                (2 * specs.len() + 1) as u64
            }
            PositionMode::Ticket => 1,
        };

        let mut cash_by_ccy = HashMap::new();
        cash_by_ccy.insert(currency.clone(), initial_capital);

        Ok(Self {
            specs,
            capital_models,
            position_mode,
            hedged_margin_gross,
            currency,
            initial_capital,
            cash: initial_capital,
            cash_by_ccy,
            bankrupt: false,
            bankruptcy_deficit: 0.0,
            bankrupt_bar: None,
            positions,
            next_position_id,
            next_trade_id: 1,
            active_indices: Vec::new(),
            has_positions: false,
            total_fees: 0.0,
            total_tax: 0.0,
            total_spread: 0.0,
            total_impact: 0.0,
            total_funding: 0.0,
            total_swap: 0.0,
            total_borrow: 0.0,
            total_margin_interest: 0.0,
            total_traded_notional: 0.0,
            closed_pnls: Vec::new(),
            peak_bar_equity: initial_capital,
            intraday_max_dd: 0.0,
            intraday_peak_gross: 0.0,
            intraday_peak_net_abs: 0.0,
            intraday_peak_margin: 0.0,
            intraday_peak_maint_margin: 0.0,
        })
    }

    #[inline]
    pub fn adjust_cash(&mut self, delta: f64) {
        self.cash += delta;
        if let Some(v) = self.cash_by_ccy.get_mut(&self.currency) {
            *v = self.cash;
        } else {
            self.cash_by_ccy.insert(self.currency.clone(), self.cash);
        }
    }

    #[inline]
    pub fn net_pos_index(&self, sym_idx: usize) -> usize {
        debug_assert_eq!(self.position_mode, PositionMode::Net);
        sym_idx
    }

    #[inline]
    pub fn dual_pos_index(&self, sym_idx: usize, side: PositionSide) -> usize {
        debug_assert_eq!(self.position_mode, PositionMode::DualSide);
        match side {
            PositionSide::Short => 2 * sym_idx + 1,
            _ => 2 * sym_idx,
        }
    }

    /// Locate position index matching `(symbol_idx, position_side, position_id)`.
    pub fn find_position_index(
        &self,
        sym_idx: usize,
        position_side: PositionSide,
        position_id: u64,
    ) -> Option<usize> {
        if position_id > 0 {
            return self.positions.iter().position(|p| p.position_id == position_id);
        }
        match self.position_mode {
            PositionMode::Net => Some(sym_idx),
            PositionMode::DualSide => Some(self.dual_pos_index(sym_idx, position_side)),
            PositionMode::Ticket => self.positions.iter().position(|p| {
                p.symbol_idx == sym_idx
                    && p.qty != 0.0
                    && (position_side == PositionSide::Net || p.position_side == position_side)
            }),
        }
    }

    /// Resolve the canonical target position index for an order across `NET`, `DUAL_SIDE`, and `TICKET`.
    ///
    /// - `NET`: always `Some(sym_idx)`.
    /// - `DUAL_SIDE`: explicit `position_side` if `Long`/`Short`; otherwise inferred from `(reduce_only, side)`
    ///   (matching `apply_fill`: closing Sell -> Long, closing Buy -> Short; opening Buy -> Long, opening Sell -> Short).
    /// - `TICKET`: explicit `position_id` if > 0; if `reduce_only`, FIFO oldest active opposite-side ticket;
    ///   otherwise `None` (opening a brand-new ticket on fill).
    pub fn resolve_position_index_for_order(
        &self,
        sym_idx: usize,
        side: OrderSide,
        position_side: PositionSide,
        position_id: u64,
        reduce_only: bool,
    ) -> Option<usize> {
        if position_id > 0 {
            return self.positions.iter().position(|p| p.position_id == position_id);
        }
        match self.position_mode {
            PositionMode::Net => Some(sym_idx),
            PositionMode::DualSide => {
                let target_side = if position_side != PositionSide::Net {
                    position_side
                } else if reduce_only {
                    if side == OrderSide::Sell {
                        PositionSide::Long
                    } else {
                        PositionSide::Short
                    }
                } else if side == OrderSide::Buy {
                    PositionSide::Long
                } else {
                    PositionSide::Short
                };
                Some(self.dual_pos_index(sym_idx, target_side))
            }
            PositionMode::Ticket => {
                if reduce_only {
                    let sign = side.sign();
                    self.positions.iter().position(|p| {
                        p.symbol_idx == sym_idx
                            && p.qty != 0.0
                            && p.qty * sign < 0.0
                            && (position_side == PositionSide::Net || p.position_side == position_side)
                    })
                } else {
                    None
                }
            }
        }
    }

    /// Total absolute open quantity across all FIFO opposite-side tickets matching `(sym_idx, side, position_side)`.
    pub fn total_opposite_ticket_qty(
        &self,
        sym_idx: usize,
        side: OrderSide,
        position_side: PositionSide,
    ) -> f64 {
        let sign = side.sign();
        self.positions
            .iter()
            .filter(|p| {
                p.symbol_idx == sym_idx
                    && p.qty != 0.0
                    && p.qty * sign < 0.0
                    && (position_side == PositionSide::Net || p.position_side == position_side)
            })
            .map(|p| p.qty.abs())
            .sum()
    }

    /// Total T+1 sellable quantity across all matching long tickets for `sym_idx`.
    pub fn total_opposite_ticket_sellable(
        &self,
        sym_idx: usize,
        side: OrderSide,
        position_side: PositionSide,
    ) -> f64 {
        let sign = side.sign();
        self.positions
            .iter()
            .filter(|p| {
                p.symbol_idx == sym_idx
                    && p.qty > 0.0
                    && p.qty * sign < 0.0
                    && (position_side == PositionSide::Net || p.position_side == position_side)
            })
            .map(|p| p.sellable_qty.max(0.0))
            .sum()
    }

    /// Net signed quantity across all open positions for `sym_idx`.
    pub fn net_qty_for_symbol(&self, sym_idx: usize) -> f64 {
        match self.position_mode {
            PositionMode::Net => self.positions[sym_idx].qty,
            PositionMode::DualSide => {
                self.positions[2 * sym_idx].qty + self.positions[2 * sym_idx + 1].qty
            }
            PositionMode::Ticket => self
                .positions
                .iter()
                .filter(|p| p.symbol_idx == sym_idx && p.qty != 0.0)
                .map(|p| p.qty)
                .sum(),
        }
    }

    /// Quantity for `(sym_idx, position_side)`.
    pub fn qty_for(&self, sym_idx: usize, position_side: PositionSide) -> f64 {
        match self.position_mode {
            PositionMode::Net => self.positions[sym_idx].qty,
            PositionMode::DualSide => match position_side {
                PositionSide::Net => {
                    self.positions[2 * sym_idx].qty + self.positions[2 * sym_idx + 1].qty
                }
                PositionSide::Long => self.positions[2 * sym_idx].qty,
                PositionSide::Short => self.positions[2 * sym_idx + 1].qty,
            },
            PositionMode::Ticket => self
                .positions
                .iter()
                .filter(|p| {
                    p.symbol_idx == sym_idx
                        && p.qty != 0.0
                        && (position_side == PositionSide::Net || p.position_side == position_side)
                })
                .map(|p| p.qty)
                .sum(),
        }
    }

    pub fn recompute_active(&mut self) {
        self.active_indices.clear();
        for (i, p) in self.positions.iter().enumerate() {
            if p.qty != 0.0 {
                self.active_indices.push(i);
            }
        }
        self.has_positions = !self.active_indices.is_empty();
    }

    pub fn total_locked_short_proceeds(&self) -> f64 {
        self.active_indices
            .iter()
            .map(|&i| self.positions[i].locked_short_proceeds)
            .sum()
    }

    /// Safe mark price resolution: falls back to `pos.last_valid_price` whenever live quote is
    /// missing (`<= 0.0` or non-finite), preventing `NaN` or zero-price false liquidations on
    /// multi-symbol tick runs before symbol B has ticked.
    #[inline]
    pub fn safe_mark_price(q: QuoteVal, pos: &PositionRs) -> f64 {
        let px = q.mark_price_for(pos.qty);
        if px.is_finite() && px > 0.0 {
            px
        } else {
            pos.last_valid_price
        }
    }

    /// Single source of truth for position net PnL across full fill close, corporate-action
    /// reverse-split zero-qty forced close, and open-at-end finalization.
    #[allow(clippy::too_many_arguments)]
    pub fn compute_position_net_pnl(
        cm: CapitalModel,
        pos: &PositionRs,
        is_long: bool,
        remaining_qty: f64,
        price: f64,
        mult: f64,
        fx: f64,
        margin_realized_already_included: bool,
    ) -> f64 {
        let costs = pos.trade_fees
            + pos.trade_tax
            + pos.trade_funding
            + pos.trade_swap
            + pos.trade_borrow;
        match cm {
            CapitalModel::MarginWallet => {
                let unreal = if margin_realized_already_included || remaining_qty == 0.0 {
                    0.0
                } else {
                    let sign = if is_long { 1.0 } else { -1.0 };
                    sign * remaining_qty * mult * (price - pos.avg_entry_price) * fx
                };
                pos.trade_realized_partial
                    + unreal
                    + pos.trade_dividends
                    + pos.trade_cash_in_lieu
                    - costs
            }
            CapitalModel::Cash | CapitalModel::StockMargin => {
                let close_val = remaining_qty * mult * price * fx;
                let gross = if is_long {
                    pos.trade_realized_partial + close_val - pos.cost_basis
                } else {
                    pos.trade_realized_partial + pos.cost_basis - close_val
                };
                gross + pos.trade_dividends + pos.trade_cash_in_lieu - costs
            }
        }
    }

    /// Close a position whose quantity dropped to zero due to a corporate action (e.g. reverse split),
    /// releasing locked short proceeds and computing PnL via `compute_position_net_pnl`.
    #[allow(clippy::too_many_arguments)]
    pub fn finalize_zero_qty_position(
        &mut self,
        pidx: usize,
        is_long: bool,
        abs_old: f64,
        bar_idx: i64,
        ex_ns: i64,
        p_ex: f64,
        lightweight: bool,
    ) -> Option<TradeRecordRs> {
        let locked = self.positions[pidx].locked_short_proceeds;
        if locked != 0.0 {
            self.adjust_cash(locked);
            self.positions[pidx].locked_short_proceeds = 0.0;
        }
        let s = self.positions[pidx].symbol_idx;
        let cm = self.capital_models[s];
        let mult = self.specs[s].contract_multiplier;
        let net_pnl = {
            let pos = &self.positions[pidx];
            Self::compute_position_net_pnl(cm, pos, is_long, 0.0, p_ex, mult, 1.0, true)
        };
        self.closed_pnls.push(net_pnl);
        let trade = if !lightweight {
            let tid = self.next_trade_id;
            self.next_trade_id += 1;
            let pos = &self.positions[pidx];
            let spec = &self.specs[s];
            let entry_notional = pos.trade_invested;
            let ret = (entry_notional > 0.0).then_some(net_pnl / entry_notional);
            Some(TradeRecordRs {
                trade_id: tid,
                position_id: pos.position_id,
                symbol_idx: s,
                symbol: spec.symbol.clone(),
                instrument_id: spec.instrument_id.clone(),
                side: if is_long {
                    "Long".to_string()
                } else {
                    "Short".to_string()
                },
                entry_bar: pos.entry_bar,
                exit_bar: Some(bar_idx),
                entry_time_ns: pos.entry_time_ns,
                exit_time_ns: Some(ex_ns),
                entry_bar_open_ns: pos.entry_bar_open_ns,
                exit_bar_open_ns: Some(ex_ns),
                entry_price: pos.avg_entry_price,
                exit_price: (p_ex > 0.0).then_some(p_ex),
                mark_price: None,
                qty: if pos.peak_qty > 0.0 {
                    pos.peak_qty
                } else {
                    abs_old
                },
                pnl: net_pnl,
                ret,
                fees: pos.trade_fees,
                spread: pos.trade_spread,
                impact: pos.trade_impact,
                funding: pos.trade_funding,
                borrow: pos.trade_borrow,
                dividends: pos.trade_dividends,
                cash_in_lieu: pos.trade_cash_in_lieu,
                mae: pos.mae,
                mfe: pos.mfe,
                bars: if bar_idx >= 0 && pos.entry_bar >= 0 {
                    (bar_idx - pos.entry_bar).max(1)
                } else {
                    1
                },
                days: if pos.entry_time_ns != 0 && ex_ns > pos.entry_time_ns {
                    (ex_ns - pos.entry_time_ns) as f64 / DAY_NS as f64
                } else {
                    0.0
                },
                exit_by: "corporate_action".to_string(),
                swap: pos.trade_swap,
                tax: pos.trade_tax,
            })
        } else {
            None
        };
        self.positions[pidx].reset_trade_state();
        if self.position_mode == PositionMode::Ticket {
            self.positions.remove(pidx);
        }
        self.recompute_active();
        trade
    }

    /// Build a mark-to-market open-at-end trade record using the canonical PnL formula.
    #[allow(clippy::too_many_arguments)]
    pub fn build_open_at_end_trade(
        &mut self,
        pidx: usize,
        mark_px: f64,
        fx: f64,
        last_bar: i64,
        end_ns: i64,
    ) -> TradeRecordRs {
        let tid = self.next_trade_id;
        self.next_trade_id += 1;
        let pos = &self.positions[pidx];
        let s = pos.symbol_idx;
        let spec = &self.specs[s];
        let cm = self.capital_models[s];
        let is_long = pos.qty > 0.0;
        let pnl = Self::compute_position_net_pnl(
            cm,
            pos,
            is_long,
            pos.qty.abs(),
            mark_px,
            spec.contract_multiplier,
            fx,
            false,
        );
        let bars = if last_bar >= 0 && pos.entry_bar >= 0 {
            (last_bar - pos.entry_bar + 1).max(1)
        } else {
            1
        };
        TradeRecordRs {
            trade_id: tid,
            position_id: pos.position_id,
            symbol_idx: s,
            symbol: spec.symbol.clone(),
            instrument_id: spec.instrument_id.clone(),
            side: if is_long {
                "Long".to_string()
            } else {
                "Short".to_string()
            },
            entry_bar: pos.entry_bar,
            exit_bar: None,
            entry_time_ns: pos.entry_time_ns,
            exit_time_ns: None,
            entry_bar_open_ns: pos.entry_bar_open_ns,
            exit_bar_open_ns: None,
            entry_price: pos.avg_entry_price,
            exit_price: None,
            mark_price: Some(mark_px),
            qty: pos.peak_qty,
            pnl,
            ret: (pos.trade_invested > 0.0).then_some(pnl / pos.trade_invested),
            fees: pos.trade_fees,
            spread: pos.trade_spread,
            impact: pos.trade_impact,
            funding: pos.trade_funding,
            borrow: pos.trade_borrow,
            dividends: pos.trade_dividends,
            cash_in_lieu: pos.trade_cash_in_lieu,
            mae: pos.mae,
            mfe: pos.mfe,
            bars,
            days: if pos.entry_time_ns != 0 && end_ns > pos.entry_time_ns {
                (end_ns - pos.entry_time_ns) as f64 / DAY_NS as f64
            } else {
                0.0
            },
            exit_by: "open at the end".to_string(),
            swap: pos.trade_swap,
            tax: pos.trade_tax,
        }
    }

    /// Fast maintenance-margin breach check (with ultra-fast single-position MarginWallet path
    /// and safe `last_valid_price` fallback when a symbol has not ticked yet).
    #[inline]
    pub fn is_margin_breached(
        &self,
        quotes: &[QuoteVal],
        fx_rates: &[f64],
        margin_fx_rates: &[f64],
    ) -> bool {
        if !self.has_positions {
            return false;
        }
        if self.active_indices.len() == 1 {
            let pos = &self.positions[self.active_indices[0]];
            let ps = pos.symbol_idx;
            if self.capital_models[ps] == CapitalModel::MarginWallet {
                let sp = &self.specs[ps];
                let px = Self::safe_mark_price(quotes[ps], pos);
                let fx = fx_rates[ps];
                let eq = self.cash + pos.qty * sp.contract_multiplier * (px - pos.avg_entry_price) * fx;
                let mm = position_maintenance_margin_amount(
                    sp,
                    CapitalModel::MarginWallet,
                    pos.qty,
                    px,
                    fx,
                    margin_fx_rates[ps],
                );
                return eq <= mm;
            }
        }
        let eq = self.equity_at(quotes, fx_rates);
        let mm = self.maintenance_margin_at(quotes, fx_rates, margin_fx_rates);
        eq <= mm
    }

    /// Mark-to-market portfolio equity using `QuoteVal` (Bid for Long, Ask for Short in real-quote mode).
    pub fn equity_at(&self, quotes: &[QuoteVal], fx_rates: &[f64]) -> f64 {
        if !self.has_positions {
            return self.cash;
        }
        let mut eq = self.cash;
        for &idx in &self.active_indices {
            let pos = &self.positions[idx];
            let s = pos.symbol_idx;
            let px = Self::safe_mark_price(quotes[s], pos);
            let fx = fx_rates[s];
            let mult = self.specs[s].contract_multiplier;
            match self.capital_models[s] {
                CapitalModel::MarginWallet => {
                    eq += pos.qty * mult * (px - pos.avg_entry_price) * fx;
                }
                CapitalModel::StockMargin => {
                    eq += pos.locked_short_proceeds + pos.qty * mult * px * fx;
                }
                CapitalModel::Cash => {
                    eq += pos.qty * mult * px * fx;
                }
            }
        }
        eq
    }

    /// Single source of truth for per-symbol initial margin contribution given aggregate
    /// `(long_qty, long_px, short_qty, short_px)` across `NET`, `DUAL_SIDE`, and `TICKET` modes.
    #[allow(clippy::too_many_arguments)]
    pub fn symbol_initial_margin(
        &self,
        sym_idx: usize,
        long_qty: f64,
        long_px: f64,
        short_qty: f64,
        short_px: f64,
        fx: f64,
        mfx: f64,
    ) -> f64 {
        if long_qty <= 0.0 && short_qty <= 0.0 {
            return 0.0;
        }
        let sp = &self.specs[sym_idx];
        let cm = self.capital_models[sym_idx];
        if cm == CapitalModel::Cash {
            return 0.0;
        }
        if self.position_mode == PositionMode::Net || self.hedged_margin_gross {
            let mut total = 0.0;
            if long_qty > 0.0 {
                total += position_initial_margin_amount(sp, cm, long_qty, long_px, fx, mfx);
            }
            if short_qty > 0.0 {
                total += position_initial_margin_amount(sp, cm, short_qty, short_px, fx, mfx);
            }
            return total;
        }
        if sp.market == MarketKind::Mt5Cfd {
            let hedged = long_qty.min(short_qty);
            let net_l = long_qty - hedged;
            let net_s = short_qty - hedged;
            let mut total = 0.0;
            if net_l > 0.0 {
                total += position_initial_margin_amount(sp, cm, net_l, long_px, fx, mfx);
            }
            if net_s > 0.0 {
                total += position_initial_margin_amount(sp, cm, net_s, short_px, fx, mfx);
            }
            if hedged > 0.0 && sp.cfd_margin_hedged > 0.0 {
                let hedge_px = 0.5 * (long_px + short_px);
                total += mt5_hedged_initial_margin_amount(sp, cm, hedged, hedge_px, fx, mfx);
            }
            total
        } else {
            // Crypto Perp DUAL_SIDE default: largest-side single-leg margin (Binance/OKX hedge mode)
            let im_l = if long_qty > 0.0 {
                position_initial_margin_amount(sp, cm, long_qty, long_px, fx, mfx)
            } else {
                0.0
            };
            let im_s = if short_qty > 0.0 {
                position_initial_margin_amount(sp, cm, short_qty, short_px, fx, mfx)
            } else {
                0.0
            };
            im_l.max(im_s)
        }
    }

    /// Aggregate active `(long_qty, long_px, short_qty, short_px)` for a single symbol `sym_idx`.
    pub fn symbol_leg_totals(&self, sym_idx: usize, quotes: &[QuoteVal]) -> (f64, f64, f64, f64) {
        let mut long_qty = 0.0;
        let mut short_qty = 0.0;
        let mut long_px = 0.0;
        let mut short_px = 0.0;
        for &idx in &self.active_indices {
            let pos = &self.positions[idx];
            if pos.symbol_idx != sym_idx {
                continue;
            }
            let px = Self::safe_mark_price(quotes[sym_idx], pos);
            if pos.qty > 0.0 {
                long_qty += pos.qty;
                long_px = px;
            } else if pos.qty < 0.0 {
                short_qty += pos.qty.abs();
                short_px = px;
            }
        }
        (long_qty, long_px, short_qty, short_px)
    }

    /// Total portfolio initial margin honoring hedged margin rules (MT5 `SYMBOL_MARGIN_HEDGED` & Perp `DUAL_SIDE`).
    pub fn initial_margin_at(
        &self,
        quotes: &[QuoteVal],
        fx_rates: &[f64],
        margin_fx_rates: &[f64],
    ) -> f64 {
        if !self.has_positions {
            return 0.0;
        }
        if self.position_mode == PositionMode::Net || self.hedged_margin_gross {
            let mut total = 0.0;
            for &idx in &self.active_indices {
                let pos = &self.positions[idx];
                let s = pos.symbol_idx;
                let px = Self::safe_mark_price(quotes[s], pos);
                total += position_initial_margin_amount(
                    &self.specs[s],
                    self.capital_models[s],
                    pos.qty.abs(),
                    px,
                    fx_rates[s],
                    margin_fx_rates[s],
                );
            }
            return total;
        }

        // Hedged margin aggregation per symbol (DUAL_SIDE / TICKET)
        let n_syms = self.specs.len();
        let mut long_qty = vec![0.0; n_syms];
        let mut short_qty = vec![0.0; n_syms];
        let mut long_px = vec![0.0; n_syms];
        let mut short_px = vec![0.0; n_syms];
        for &idx in &self.active_indices {
            let pos = &self.positions[idx];
            let s = pos.symbol_idx;
            let px = Self::safe_mark_price(quotes[s], pos);
            if pos.qty > 0.0 {
                long_qty[s] += pos.qty;
                long_px[s] = px;
            } else if pos.qty < 0.0 {
                short_qty[s] += pos.qty.abs();
                short_px[s] = px;
            }
        }
        let mut total = 0.0;
        for s in 0..n_syms {
            if long_qty[s] == 0.0 && short_qty[s] == 0.0 {
                continue;
            }
            total += self.symbol_initial_margin(
                s,
                long_qty[s],
                long_px[s],
                short_qty[s],
                short_px[s],
                fx_rates[s],
                margin_fx_rates[s],
            );
        }
        total
    }

    /// Total portfolio maintenance margin honoring hedged margin rules.
    pub fn maintenance_margin_at(
        &self,
        quotes: &[QuoteVal],
        fx_rates: &[f64],
        margin_fx_rates: &[f64],
    ) -> f64 {
        if !self.has_positions {
            return 0.0;
        }
        if self.position_mode == PositionMode::Net || self.hedged_margin_gross {
            let mut total = 0.0;
            for &idx in &self.active_indices {
                let pos = &self.positions[idx];
                let s = pos.symbol_idx;
                let mut px = quotes[s].mark_price_for(pos.qty);
                if !px.is_finite() || px <= 0.0 {
                    px = pos.last_valid_price;
                }
                total += position_maintenance_margin_amount(
                    &self.specs[s],
                    self.capital_models[s],
                    pos.qty,
                    px,
                    fx_rates[s],
                    margin_fx_rates[s],
                );
            }
            return total;
        }

        let n_syms = self.specs.len();
        let mut long_qty = vec![0.0; n_syms];
        let mut short_qty = vec![0.0; n_syms];
        let mut long_px = vec![0.0; n_syms];
        let mut short_px = vec![0.0; n_syms];
        for &idx in &self.active_indices {
            let pos = &self.positions[idx];
            let s = pos.symbol_idx;
            let mut px = quotes[s].mark_price_for(pos.qty);
            if !px.is_finite() || px <= 0.0 {
                px = pos.last_valid_price;
            }
            if pos.qty > 0.0 {
                long_qty[s] += pos.qty;
                long_px[s] = px;
            } else if pos.qty < 0.0 {
                short_qty[s] += pos.qty.abs();
                short_px[s] = px;
            }
        }
        let mut total = 0.0;
        for s in 0..n_syms {
            if long_qty[s] == 0.0 && short_qty[s] == 0.0 {
                continue;
            }
            let sp = &self.specs[s];
            let cm = self.capital_models[s];
            let fx = fx_rates[s];
            let mfx = margin_fx_rates[s];
            if sp.market == MarketKind::Mt5Cfd {
                let hedged = long_qty[s].min(short_qty[s]);
                let net_l = long_qty[s] - hedged;
                let net_s = short_qty[s] - hedged;
                if net_l > 0.0 {
                    total += position_maintenance_margin_amount(sp, cm, net_l, long_px[s], fx, mfx);
                }
                if net_s > 0.0 {
                    total += position_maintenance_margin_amount(sp, cm, -net_s, short_px[s], fx, mfx);
                }
                if hedged > 0.0 && sp.cfd_margin_hedged > 0.0 {
                    let hedge_px = 0.5 * (long_px[s] + short_px[s]);
                    total += mt5_hedged_maintenance_margin_amount(sp, cm, hedged, hedge_px, fx, mfx);
                }
            } else {
                let mm_l = if long_qty[s] > 0.0 {
                    position_maintenance_margin_amount(sp, cm, long_qty[s], long_px[s], fx, mfx)
                } else {
                    0.0
                };
                let mm_s = if short_qty[s] > 0.0 {
                    position_maintenance_margin_amount(sp, cm, -short_qty[s], short_px[s], fx, mfx)
                } else {
                    0.0
                };
                total += mm_l.max(mm_s);
            }
        }
        total
    }

    /// O(1) lightweight equity peak / drawdown update (skips exposure & margin scans in sweep mode).
    #[inline]
    pub fn update_intraday_peaks_light(&mut self, eq: f64) {
        if eq > self.peak_bar_equity {
            self.peak_bar_equity = eq;
        } else if self.peak_bar_equity > 0.0 {
            let dd = (eq / self.peak_bar_equity) - 1.0;
            if dd < self.intraday_max_dd {
                self.intraday_max_dd = dd;
            }
        }
    }

    /// O(1) / O(|held|) bar/tick risk peak update.
    pub fn update_intraday_peaks(
        &mut self,
        eq: f64,
        quotes: &[QuoteVal],
        fx_rates: &[f64],
        margin_fx_rates: &[f64],
        liquidation_possible: bool,
    ) {
        if eq > self.peak_bar_equity {
            self.peak_bar_equity = eq;
        } else if self.peak_bar_equity > 0.0 {
            let dd = (eq / self.peak_bar_equity) - 1.0;
            if dd < self.intraday_max_dd {
                self.intraday_max_dd = dd;
            }
        }
        if !self.has_positions || eq <= 0.0 {
            return;
        }
        let mut long_mv = 0.0;
        let mut short_mv = 0.0;
        for &idx in &self.active_indices {
            let pos = &self.positions[idx];
            let s = pos.symbol_idx;
            let mut px = quotes[s].mark_price_for(pos.qty);
            if !px.is_finite() || px <= 0.0 {
                px = pos.last_valid_price;
            }
            let mv = pos.qty.abs() * self.specs[s].contract_multiplier * px * fx_rates[s];
            if pos.qty > 0.0 {
                long_mv += mv;
            } else if pos.qty < 0.0 {
                short_mv += mv;
            }
        }
        let gross = (long_mv + short_mv) / eq;
        let net_abs = (long_mv - short_mv).abs() / eq;
        if gross > self.intraday_peak_gross {
            self.intraday_peak_gross = gross;
        }
        if net_abs > self.intraday_peak_net_abs {
            self.intraday_peak_net_abs = net_abs;
        }
        if liquidation_possible {
            let im = self.initial_margin_at(quotes, fx_rates, margin_fx_rates);
            let mm = self.maintenance_margin_at(quotes, fx_rates, margin_fx_rates);
            if im > self.intraday_peak_margin {
                self.intraday_peak_margin = im;
            }
            if mm > self.intraday_peak_maint_margin {
                self.intraday_peak_maint_margin = mm;
            }
        }
    }

    #[inline]
    pub fn update_excursion(pos: &mut PositionRs, price: f64) {
        let anchor = pos.excursion_anchor;
        if anchor <= 0.0 || !price.is_finite() || price <= 0.0 {
            return;
        }
        let mv = if pos.qty > 0.0 {
            price / anchor - 1.0
        } else if pos.qty < 0.0 {
            1.0 - price / anchor
        } else {
            return;
        };
        if mv < pos.mae {
            pos.mae = mv;
        }
        if mv > pos.mfe {
            pos.mfe = mv;
        }
    }

    pub fn resolve_exit_reason(order: &OrderRs) -> String {
        if order.is_liquidation {
            return "liquidation".to_string();
        }
        if order.is_delisting_exit {
            return "delisted".to_string();
        }
        if let Some(rest) = order.tag.strip_prefix("exit:") {
            return if rest.is_empty() {
                "signal".to_string()
            } else {
                rest.to_string()
            };
        }
        match order.order_type {
            OrderType::StopMarket | OrderType::StopLimit => "stop".to_string(),
            OrderType::TrailingStop => "trail".to_string(),
            OrderType::TakeProfit => "target".to_string(),
            OrderType::Limit => "limit".to_string(),
            OrderType::Market => {
                if order.tag.is_empty() {
                    "signal".to_string()
                } else {
                    order.tag.clone()
                }
            }
        }
    }

    /// Apply a fill to the target position (creating a new ticket in `TICKET` mode if opening).
    /// Returns `(position_id, closed_qty, opened_qty, position_closed_completely, optional_closed_trade)`.
    #[allow(clippy::too_many_arguments)]
    pub fn apply_fill(
        &mut self,
        order: &OrderRs,
        bar_idx: i64,
        open_ns: i64,
        fill_time_ns: i64,
        qty: f64,
        exec_px: f64,
        fee: f64,
        tax: f64,
        spread_cost: f64,
        impact_cost: f64,
        fx: f64,
        tax_fx: f64,
        phase: u8,
        bar_open_px: Option<f64>,
        lightweight: bool,
    ) -> (u64, f64, f64, bool, Option<TradeRecordRs>) {
        let s = order.symbol_idx;
        let spec = &self.specs[s];
        let mult = spec.contract_multiplier;
        let cm = self.capital_models[s];
        let t1 = is_t_plus_1(spec);
        let signed_qty = if order.side == OrderSide::Buy { qty } else { -qty };

        let fee_base = fee * fx;
        let tax_base = tax * tax_fx;
        let spread_base = spread_cost * fx;
        let impact_base = impact_cost * fx;
        let total_fee_base = fee_base + tax_base;

        self.total_fees += fee_base;
        self.total_tax += tax_base;
        self.total_spread += spread_base;
        self.total_impact += impact_base;
        self.total_traded_notional += (qty * mult * exec_px * fx).abs();

        // Resolve or allocate target position index
        let pos_idx = match self.position_mode {
            PositionMode::Net => s,
            PositionMode::DualSide => {
                let target_side = if order.position_side != PositionSide::Net {
                    order.position_side
                } else if order.reduce_only {
                    // Closing order: Sell closes Long, Buy closes Short
                    if order.side == OrderSide::Sell {
                        PositionSide::Long
                    } else {
                        PositionSide::Short
                    }
                } else {
                    // Opening order: Buy opens Long, Sell opens Short
                    if order.side == OrderSide::Buy {
                        PositionSide::Long
                    } else {
                        PositionSide::Short
                    }
                };
                self.dual_pos_index(s, target_side)
            }
            PositionMode::Ticket => {
                if order.position_id > 0 {
                    self.positions
                        .iter()
                        .position(|p| p.position_id == order.position_id)
                        .unwrap_or_else(|| {
                            let pid = self.next_position_id;
                            self.next_position_id += 1;
                            let pside = if order.side == OrderSide::Buy {
                                PositionSide::Long
                            } else {
                                PositionSide::Short
                            };
                            self.positions.push(PositionRs::new(
                                pid,
                                s,
                                spec.symbol.clone(),
                                pside,
                            ));
                            self.positions.len() - 1
                        })
                } else if order.reduce_only {
                    // FIFO close oldest opposite ticket for this symbol
                    self.positions
                        .iter()
                        .position(|p| {
                            p.symbol_idx == s
                                && p.qty != 0.0
                                && p.qty * signed_qty < 0.0
                        })
                        .unwrap_or_else(|| {
                            let pid = self.next_position_id;
                            self.next_position_id += 1;
                            let pside = if order.side == OrderSide::Buy {
                                PositionSide::Long
                            } else {
                                PositionSide::Short
                            };
                            self.positions.push(PositionRs::new(
                                pid,
                                s,
                                spec.symbol.clone(),
                                pside,
                            ));
                            self.positions.len() - 1
                        })
                } else {
                    // Every new non-reduce-only fill opens an independent ticket!
                    let pid = self.next_position_id;
                    self.next_position_id += 1;
                    let pside = if order.side == OrderSide::Buy {
                        PositionSide::Long
                    } else {
                        PositionSide::Short
                    };
                    self.positions.push(PositionRs::new(
                        pid,
                        s,
                        spec.symbol.clone(),
                        pside,
                    ));
                    self.positions.len() - 1
                }
            }
        };

        let position_id = self.positions[pos_idx].position_id;
        let slot_side = self.positions[pos_idx].position_side;
        let old_qty = self.positions[pos_idx].qty;
        let qty_tol = rel_tol(old_qty.abs().max(signed_qty.abs()));
        let mut new_qty = old_qty + signed_qty;
        if new_qty.abs() <= qty_tol {
            new_qty = 0.0;
        }

        // Defense-in-depth slot-sign invariant for DUAL_SIDE & TICKET:
        // a Long slot/ticket can never hold qty < 0 and a Short slot/ticket can never hold qty > 0.
        if self.position_mode != PositionMode::Net {
            if (slot_side == PositionSide::Long && new_qty < 0.0)
                || (slot_side == PositionSide::Short && new_qty > 0.0)
            {
                new_qty = 0.0;
            }
        }

        let (closed_qty, opened_qty) = if old_qty == 0.0 || old_qty * signed_qty > 0.0 {
            if self.position_mode != PositionMode::Net
                && ((slot_side == PositionSide::Long && signed_qty < 0.0)
                    || (slot_side == PositionSide::Short && signed_qty > 0.0))
            {
                (0.0, 0.0)
            } else {
                (0.0, signed_qty.abs())
            }
        } else if signed_qty.abs() <= old_qty.abs() + qty_tol {
            (signed_qty.abs().min(old_qty.abs()), 0.0)
        } else if self.position_mode != PositionMode::Net
            && ((slot_side == PositionSide::Long && signed_qty < 0.0)
                || (slot_side == PositionSide::Short && signed_qty > 0.0))
        {
            (old_qty.abs(), 0.0)
        } else {
            (old_qty.abs(), signed_qty.abs() - old_qty.abs())
        };

        // Update cash & locked_short_proceeds
        match cm {
            CapitalModel::MarginWallet => {
                if closed_qty > 0.0 {
                    let sign_old = if old_qty > 0.0 { 1.0 } else { -1.0 };
                    let avg_e = self.positions[pos_idx].avg_entry_price;
                    let realized = sign_old * closed_qty * mult * (exec_px - avg_e) * fx;
                    self.adjust_cash(realized);
                    self.positions[pos_idx].trade_realized_partial += realized;
                }
                self.adjust_cash(-total_fee_base);
            }
            CapitalModel::StockMargin => {
                if old_qty >= 0.0 && signed_qty > 0.0 {
                    self.adjust_cash(-(qty * mult * exec_px * fx) - total_fee_base);
                } else if old_qty > 0.0 && signed_qty < 0.0 {
                    if closed_qty > 0.0 {
                        self.adjust_cash(closed_qty * mult * exec_px * fx);
                    }
                    if opened_qty > 0.0 {
                        self.positions[pos_idx].locked_short_proceeds +=
                            opened_qty * mult * exec_px * fx;
                    }
                    self.adjust_cash(-total_fee_base);
                } else if old_qty <= 0.0 && signed_qty < 0.0 {
                    self.positions[pos_idx].locked_short_proceeds += qty * mult * exec_px * fx;
                    self.adjust_cash(-total_fee_base);
                } else {
                    if closed_qty > 0.0 {
                        let frac = closed_qty / old_qty.abs();
                        let released = self.positions[pos_idx].locked_short_proceeds * frac;
                        self.positions[pos_idx].locked_short_proceeds -= released;
                        self.adjust_cash(released - closed_qty * mult * exec_px * fx);
                    }
                    if opened_qty > 0.0 {
                        self.adjust_cash(-(opened_qty * mult * exec_px * fx));
                    }
                    self.adjust_cash(-total_fee_base);
                }
            }
            CapitalModel::Cash => {
                if order.side == OrderSide::Buy {
                    self.adjust_cash(-(qty * mult * exec_px * fx) - total_fee_base);
                } else {
                    self.adjust_cash(qty * mult * exec_px * fx - total_fee_base);
                }
            }
        }

        let (close_share, open_share) = if closed_qty > 0.0 && opened_qty > 0.0 && qty > 0.0 {
            (closed_qty / qty, opened_qty / qty)
        } else if closed_qty > 0.0 {
            (1.0, 0.0)
        } else {
            (0.0, 1.0)
        };

        let mut closed_trade: Option<TradeRecordRs> = None;
        let mut position_closed_completely = false;

        if closed_qty > 0.0 {
            {
                let pos = &mut self.positions[pos_idx];
                if pos.excursion_anchor > 0.0 {
                    Self::update_excursion(pos, exec_px);
                    if phase == 2 {
                        if let Some(op) = bar_open_px {
                            if pos.entry_bar < bar_idx {
                                Self::update_excursion(pos, op);
                            }
                        }
                    }
                }
                pos.trade_fees += fee_base * close_share;
                pos.trade_tax += tax_base * close_share;
                pos.trade_spread += spread_base * close_share;
                pos.trade_impact += impact_base * close_share;
            }

            if new_qty == 0.0 || (old_qty * new_qty < 0.0) {
                position_closed_completely = true;
                let pos = &mut self.positions[pos_idx];
                let is_long = old_qty > 0.0;
                let net_pnl = Self::compute_position_net_pnl(
                    cm,
                    pos,
                    is_long,
                    closed_qty,
                    exec_px,
                    mult,
                    fx,
                    true,
                );
                self.closed_pnls.push(net_pnl);
                if !lightweight {
                    let entry_notional = pos.trade_invested;
                    let ret = if entry_notional > 0.0 {
                        Some(net_pnl / entry_notional)
                    } else {
                        None
                    };
                    let exit_by = Self::resolve_exit_reason(order);
                    let tid = self.next_trade_id;
                    self.next_trade_id += 1;
                    closed_trade = Some(TradeRecordRs {
                        trade_id: tid,
                        position_id,
                        symbol_idx: s,
                        symbol: self.specs[s].symbol.clone(),
                        instrument_id: self.specs[s].instrument_id.clone(),
                        side: if is_long {
                            "Long".to_string()
                        } else {
                            "Short".to_string()
                        },
                        entry_bar: pos.entry_bar,
                        exit_bar: Some(bar_idx),
                        entry_time_ns: pos.entry_time_ns,
                        exit_time_ns: Some(fill_time_ns),
                        entry_bar_open_ns: pos.entry_bar_open_ns,
                        exit_bar_open_ns: Some(open_ns),
                        entry_price: pos.avg_entry_price,
                        exit_price: Some(exec_px),
                        mark_price: None,
                        qty: pos.peak_qty,
                        pnl: net_pnl,
                        ret,
                        fees: pos.trade_fees,
                        spread: pos.trade_spread,
                        impact: pos.trade_impact,
                        funding: pos.trade_funding,
                        borrow: pos.trade_borrow,
                        dividends: pos.trade_dividends,
                        cash_in_lieu: pos.trade_cash_in_lieu,
                        mae: pos.mae,
                        mfe: pos.mfe,
                        bars: (bar_idx - pos.entry_bar + if phase >= 2 { 1 } else { 0 }).max(1),
                        days: if pos.entry_time_ns != 0 {
                            (fill_time_ns - pos.entry_time_ns) as f64 / DAY_NS as f64
                        } else {
                            0.0
                        },
                        exit_by,
                        swap: pos.trade_swap,
                        tax: pos.trade_tax,
                    });
                }
                let saved_locked = pos.locked_short_proceeds;
                pos.reset_trade_state();
                pos.locked_short_proceeds = if new_qty < 0.0 { saved_locked } else { 0.0 };
            } else {
                let pos = &mut self.positions[pos_idx];
                let frac_closed = closed_qty / old_qty.abs();
                if cm != CapitalModel::MarginWallet {
                    if old_qty > 0.0 {
                        pos.trade_realized_partial +=
                            closed_qty * mult * exec_px * fx - pos.cost_basis * frac_closed;
                    } else {
                        pos.trade_realized_partial +=
                            pos.cost_basis * frac_closed - closed_qty * mult * exec_px * fx;
                    }
                    pos.cost_basis *= 1.0 - frac_closed;
                }
                pos.qty = new_qty;
                if old_qty > 0.0 {
                    pos.sellable_qty = (pos.sellable_qty - closed_qty).max(0.0);
                }
            }
        }

        if opened_qty > 0.0 {
            let opened_notional_base = opened_qty * mult * exec_px * fx;
            let pos = &mut self.positions[pos_idx];
            pos.trade_invested += opened_notional_base;
            if pos.qty == 0.0 {
                pos.qty = if order.side == OrderSide::Buy {
                    opened_qty
                } else {
                    -opened_qty
                };
                pos.avg_entry_price = exec_px;
                pos.excursion_anchor = exec_px;
                pos.cost_basis = opened_notional_base;
                pos.entry_bar = bar_idx;
                pos.entry_time_ns = fill_time_ns;
                pos.entry_bar_open_ns = open_ns;
                pos.peak_qty = opened_qty;
                pos.mae = 0.0;
                pos.mfe = 0.0;
                pos.trade_fees = fee_base * open_share;
                pos.trade_tax = tax_base * open_share;
                pos.trade_spread = spread_base * open_share;
                pos.trade_impact = impact_base * open_share;
                pos.entry_tag = order.tag.clone();
                if t1 {
                    pos.sellable_qty = 0.0;
                } else {
                    pos.sellable_qty = if pos.qty > 0.0 { opened_qty } else { 0.0 };
                }
            } else {
                let prev_abs = pos.qty.abs();
                let tot_abs = prev_abs + opened_qty;
                pos.avg_entry_price = (pos.avg_entry_price * prev_abs + exec_px * opened_qty) / tot_abs;
                pos.excursion_anchor = pos.avg_entry_price;
                pos.cost_basis += opened_notional_base;
                pos.qty = if pos.qty > 0.0 { tot_abs } else { -tot_abs };
                pos.peak_qty = pos.peak_qty.max(tot_abs);
                pos.trade_fees += fee_base;
                pos.trade_tax += tax_base;
                pos.trade_spread += spread_base;
                pos.trade_impact += impact_base;
                if !t1 && pos.qty > 0.0 {
                    pos.sellable_qty = pos.qty;
                }
            }
        }

        {
            let pos = &mut self.positions[pos_idx];
            pos.last_valid_price = exec_px;
            pos.last_valid_bar = bar_idx;
            pos.last_valid_fx = fx;
        }
        // In TICKET mode remove dead zero-qty closed ticket slots in FIFO-preserving order
        if self.position_mode == PositionMode::Ticket && self.positions[pos_idx].qty == 0.0 {
            self.positions.remove(pos_idx);
        }
        self.recompute_active();

        (position_id, closed_qty, opened_qty, position_closed_completely, closed_trade)
    }

    /// Resolve causal `deposit_fx_rate` across all 5 MT5 branches matching `clock.py:deposit_fx_rate_at`.
    #[allow(clippy::too_many_arguments)]
    pub fn resolve_deposit_fx_rate(
        &self,
        sym_idx: usize,
        price: f64,
        fx_row: &[f64],
        margin_fx_row: Option<&[f64]>,
        tax_fx_row: Option<&[f64]>,
    ) -> Option<f64> {
        let spec = &self.specs[sym_idx];
        let tv_ccy = norm_ccy(&spec.cfd_tick_value_currency);
        let acct_ccy = norm_ccy(&self.currency);
        if tv_ccy.is_empty() || acct_ccy.is_empty() || tv_ccy == acct_ccy {
            return Some(1.0);
        }
        let profit_ccy = norm_ccy(&spec.currency);
        if !profit_ccy.is_empty() && tv_ccy == profit_ccy {
            return Some(fx_row[sym_idx]);
        }
        if let Some(mfx) = margin_fx_row {
            if !spec.cfd_currency_margin.is_empty() && tv_ccy == norm_ccy(&spec.cfd_currency_margin)
            {
                let v = mfx[sym_idx];
                if v.is_finite() && v > 0.0 {
                    return Some(v);
                }
            }
        }
        let base_ccy = norm_ccy(&spec.cfd_currency_base);
        if !base_ccy.is_empty()
            && !profit_ccy.is_empty()
            && tv_ccy == base_ccy
            && base_ccy != profit_ccy
            && price.is_finite()
            && price > 0.0
        {
            return Some(price * fx_row[sym_idx]);
        }
        // Cross-symbol FX table scan
        for (other_s, other_spec) in self.specs.iter().enumerate() {
            if other_s != sym_idx && norm_ccy(&other_spec.currency) == tv_ccy {
                let v = fx_row[other_s];
                if v.is_finite() && v > 0.0 {
                    return Some(v);
                }
            }
        }
        if let Some(mfx) = margin_fx_row {
            for (other_s, other_spec) in self.specs.iter().enumerate() {
                if other_s != sym_idx
                    && !other_spec.cfd_currency_margin.is_empty()
                    && norm_ccy(&other_spec.cfd_currency_margin) == tv_ccy
                {
                    let v = mfx[other_s];
                    if v.is_finite() && v > 0.0 {
                        return Some(v);
                    }
                }
            }
        }
        if let Some(tfx) = tax_fx_row {
            for (other_s, other_spec) in self.specs.iter().enumerate() {
                if other_s != sym_idx
                    && !other_spec.tax_currency.is_empty()
                    && norm_ccy(&other_spec.tax_currency) == tv_ccy
                {
                    let v = tfx[other_s];
                    if v.is_finite() && v > 0.0 {
                        return Some(v);
                    }
                }
            }
        }
        None
    }

    /// Resolve causal `margin_fx_rate` matching `clock.py:margin_fx_rate_at`.
    pub fn resolve_margin_fx_rate(
        &self,
        sym_idx: usize,
        price: f64,
        fx_rate: f64,
        margin_fx_override: Option<f64>,
    ) -> f64 {
        let spec = &self.specs[sym_idx];
        let m_ccy = norm_ccy(&spec.cfd_currency_margin);
        if m_ccy.is_empty() {
            return fx_rate;
        }
        if m_ccy == norm_ccy(&self.currency) {
            return 1.0;
        }
        if let Some(v) = margin_fx_override {
            if v.is_finite() && v > 0.0 {
                return v;
            }
        }
        let profit_ccy = norm_ccy(&spec.currency);
        if !profit_ccy.is_empty() && m_ccy == profit_ccy {
            return fx_rate;
        }
        let base_ccy = norm_ccy(&spec.cfd_currency_base);
        if !base_ccy.is_empty()
            && m_ccy == base_ccy
            && base_ccy != profit_ccy
            && price.is_finite()
            && price > 0.0
        {
            return price * fx_rate;
        }
        fx_rate
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn resolve_margin_fx_rate_distinguishes_cfd_from_fx_direct_pair() {
        let mut de40 = InstrumentSpecRs::default();
        de40.symbol = "DE40".to_string();
        de40.market = MarketKind::Mt5Cfd;
        de40.currency = "EUR".to_string();
        de40.cfd_currency_base = "EUR".to_string();
        de40.cfd_currency_profit = "EUR".to_string();
        de40.cfd_currency_margin = "EUR".to_string();

        let mut eurusd = InstrumentSpecRs::default();
        eurusd.symbol = "EURUSD".to_string();
        eurusd.market = MarketKind::Mt5Cfd;
        eurusd.currency = "USD".to_string();
        eurusd.cfd_currency_base = "EUR".to_string();
        eurusd.cfd_currency_profit = "USD".to_string();
        eurusd.cfd_currency_margin = "EUR".to_string();

        let ledger = PortfolioLedger::new(
            vec![de40, eurusd],
            100_000.0,
            "USD".to_string(),
            true,
            PositionMode::Net,
            false,
        )
        .expect("valid ledger");

        // DE40: margin_ccy == profit_ccy == EUR -> fx_rate (1.10), NOT 18000 * 1.10
        let mfx_de = ledger.resolve_margin_fx_rate(0, 18000.0, 1.10, None);
        assert!((mfx_de - 1.10).abs() < 1e-12, "got {mfx_de}");

        // EURUSD: margin_ccy == base_ccy == EUR != profit_ccy (USD) -> price * fx_rate (1.10)
        let mfx_fx = ledger.resolve_margin_fx_rate(1, 1.10, 1.0, None);
        assert!((mfx_fx - 1.10).abs() < 1e-12, "got {mfx_fx}");
    }
}
