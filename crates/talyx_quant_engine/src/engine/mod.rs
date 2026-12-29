//! Core `SimulationCore` uniting `SimulatedVenue`, `PortfolioLedger`, `InstrumentRules`,
//! `PricePointMatcher`, streaming primitives, and G6 `StreamingParquetSink`.
//!
//! Strict Reentrancy Isolation: `SimulationCore` NEVER invokes Python directly.
//! All strategy callbacks are yielded as `CallbackDispatch` structs so `driver`
//! releases the `CoreCell` lock BEFORE invoking any `StrategyHost` callback.
use std::collections::{HashMap, HashSet};

use crate::event_clock::CancelFlag;
use crate::ledger::{PortfolioLedger, QuoteVal};
use crate::parquet_sink::StreamingParquetSink;
use crate::rules::{
    has_stock_margin_close_hook, is_t_plus_1, iso_from_ordinal, norm_ccy, strict_quote_currency,
    supports_funding,
};
use crate::streaming::{
    BarAggregator, QuotePriceBasis, RollingHistoryBuffer, StreamingIndicatorEngine,
};
use crate::types::{
    CapitalModel, EngineConfigRs, FillRs, InstrumentSpecRs, LedgerEntryRs,
    MarketKind, OrderRs, PositionRs, TickAuxData, TradeRecordRs, TriggerBasis, WarningRs,
};
use crate::venue::{SimulatedVenue, VenueWarmupStash};

pub mod bar_step;
pub mod execution;
pub mod lifecycle;
pub mod orders;
pub mod risk;
pub mod state;
pub mod tick_step;

pub(super) struct WarmupIsolationStash {
    pub(super) cash: f64,
    pub(super) cash_by_ccy: HashMap<String, f64>,
    pub(super) positions: Vec<PositionRs>,
    pub(super) active_indices: Vec<usize>,
    pub(super) has_positions: bool,
    pub(super) bankrupt: bool,
    pub(super) bankruptcy_deficit: f64,
    pub(super) bankrupt_bar: Option<i64>,
    pub(super) venue: VenueWarmupStash,
    pub(super) event_quotes: Vec<QuoteVal>,
    pub(super) live_bids: Vec<f64>,
    pub(super) live_asks: Vec<f64>,
    pub(super) live_last: Vec<f64>,
    pub(super) live_mark: Vec<f64>,
    pub(super) live_index: Vec<f64>,
    pub(super) has_live_real_quote: Vec<bool>,
    pub(super) prev_session_id: Vec<i32>,
    pub(super) fx_cache: Vec<f64>,
    pub(super) tax_fx_cache: Vec<f64>,
    pub(super) margin_fx_cache: Vec<f64>,
    pub(super) has_explicit_margin_fx: Vec<bool>,
    pub(super) last_trade_vol_ts: Vec<i64>,
    pub(super) trade_vol_avail: Vec<f64>,
    pub(super) trade_vol_used: Vec<f64>,
    pub(super) timers: Vec<(u32, i64, i64)>,
    pub(super) ticks_processed: u64,
    pub(super) callbacks_dispatched: u64,
    pub(super) current_bar: i64,
    pub(super) visible_bar: i64,
    pub(super) event_ns: i64,
}

/// Events yielded to the host layer AFTER Rust releases the `CoreCell` lock.
#[derive(Clone, Debug)]
pub enum CallbackDispatch {
    OnFill(FillRs),
    OnOrderAccepted(OrderRs),
    OnOrderModified(OrderRs),
    OnOrderCancelled(OrderRs),
    OnOrderRejected(OrderRs),
    OnOrderStatus(OrderRs),
    OnCorporateAction {
        symbol: String,
        instrument_id: String,
        ex_date: String,
        split_ratio: f64,
        cash_dividend: f64,
        prev_close: f64,
        ex_price: f64,
        price_scale: f64,
        source: String,
    },
    Log {
        ts_ms: i64,
        kind: String,
        instrument: Option<String>,
        text: String,
    },
}

/// Strategy callback presence bitmask so Rust never builds callback structs nobody listens to.
#[derive(Clone, Copy, Debug, Default)]
pub struct StrategyHooks {
    pub on_start: bool,
    pub on_bars: bool,
    pub on_bar: bool,
    pub on_tick: bool,
    pub on_trade: bool,
    pub on_timer: bool,
    pub on_fill: bool,
    pub on_order_accepted: bool,
    pub on_order_modified: bool,
    pub on_order_cancelled: bool,
    pub on_order_rejected: bool,
    pub on_order_status: bool,
    pub on_corporate_action: bool,
}

/// Core simulation engine state.
pub struct SimulationCore {
    pub config: EngineConfigRs,
    pub ledger: PortfolioLedger,
    pub venue: SimulatedVenue,
    pub hooks: StrategyHooks,
    pub cancel_flag: CancelFlag,

    // Optional auxiliary event tables for pure Tick / Trade mode
    pub tick_aux: Option<TickAuxData>,

    // Runtime state
    pub current_bar: i64,
    pub visible_bar: i64,
    pub event_ns: i64,
    pub warmup_mode: bool,
    pub in_coarse_ohlc: bool,
    pub event_quotes: Vec<QuoteVal>,
    pub live_bids: Vec<f64>,
    pub live_asks: Vec<f64>,
    pub live_last: Vec<f64>,
    pub live_mark: Vec<f64>,
    pub live_index: Vec<f64>,
    pub has_live_real_quote: Vec<bool>,
    pub tick_mark_index_warned: bool,

    // Per-symbol cursors & flags
    pub next_ca_idx: Vec<usize>,
    pub next_funding_idx: Vec<usize>,
    pub next_funding_ns: i64,
    pub prev_session_id: Vec<i32>,
    pub pending_liquidation_syms: HashSet<usize>,
    pub last_trade_vol_ts: Vec<i64>,
    pub trade_vol_avail: Vec<f64>,
    pub trade_vol_used: Vec<f64>,
    pub magnifier_vol_avail: Option<f64>,
    pub magnifier_vol_used: f64,
    pub(super) warmup_stash: Option<WarmupIsolationStash>,
    pub margin_interest_charged_bar: i64,
    pub margin_interest_charged_session: i32,

    // Capability short-circuit flags
    pub has_funding: bool,
    pub has_swap: bool,
    pub has_t_plus_1: bool,
    pub has_ca: bool,
    pub has_delistings: bool,
    pub liquidation_possible: bool,
    pub needs_interest_close: bool,
    pub use_mark_by_sym: Vec<bool>,
    pub volume_caps: bool,
    pub has_cfd_margin_ccy: bool,
    pub base_margin_ccy_by_sym: Vec<bool>,
    pub has_explicit_margin_fx: Vec<bool>,

    // Recorded tables & pending callback queue
    pub fills: Vec<FillRs>,
    pub trades: Vec<TradeRecordRs>,
    pub ledger_entries: Vec<LedgerEntryRs>,
    pub warnings: Vec<WarningRs>,
    pub pending_callbacks: Vec<CallbackDispatch>,
    pub parquet_sink: Option<StreamingParquetSink>,
    pub streamed_tables_dir: Option<String>,
    pub fills_total: u64,
    pub orders_total: u64,
    pub trades_total: u64,
    pub ledger_total: u64,

    // Reusable streaming primitives (for tick/live modes)
    pub history_buf: RollingHistoryBuffer,
    pub stream_indicators: StreamingIndicatorEngine,
    pub bar_aggregators: Vec<(u16, BarAggregator)>,

    // Periodic timer registrations `(timer_id, interval_ns, next_fire_ns)`
    pub timers: Vec<(u32, i64, i64)>,

    // Current-event FX caches
    pub fx_cache: Vec<f64>,
    pub tax_fx_cache: Vec<f64>,
    pub margin_fx_cache: Vec<f64>,

    // Stats counters
    pub ticks_processed: u64,
    pub callbacks_dispatched: u64,
    pub reentry_depth: u32,
}

impl SimulationCore {
    #[allow(clippy::too_many_arguments)]
    pub fn new(
        specs: Vec<InstrumentSpecRs>,
        mut config: EngineConfigRs,
        has_fx_rates: bool,
        has_corporate_actions: bool,
        has_funding_events: bool,
        has_mark_prices: bool,
        first_funding_ns: i64,
        hooks: StrategyHooks,
        cancel_flag: CancelFlag,
    ) -> Result<Self, String> {
        if specs.is_empty() {
            return Err("MarketData must contain at least one instrument.".to_string());
        }
        let n_syms = specs.len();

        // Currency validation
        let acct_ccy = config.currency.trim().to_ascii_uppercase();
        let norm_acct = norm_ccy(&acct_ccy);
        if !has_fx_rates {
            let mut raw_ccys: Vec<String> = specs
                .iter()
                .map(|s| s.currency.trim().to_ascii_uppercase())
                .collect();
            raw_ccys.sort();
            raw_ccys.dedup();
            let mut norm_ccys: Vec<String> = raw_ccys.iter().map(|c| norm_ccy(c)).collect();
            norm_ccys.sort();
            norm_ccys.dedup();
            if norm_ccys.len() > 1 {
                return Err(format!(
                    "Multi-currency strategy requires causal fx_rates in MarketData; got currencies {:?}.",
                    raw_ccys
                ));
            }
            let only_norm = &norm_ccys[0];
            if only_norm != &norm_acct {
                let only_raw = &raw_ccys[0];
                if specs.iter().any(|s| strict_quote_currency(s.market)) {
                    return Err(format!(
                        "Instrument quote currency ({only_raw}) must match account currency ({acct_ccy})."
                    ));
                }
                config.currency = only_raw.clone();
            } else {
                config.currency = acct_ccy;
            }
        } else {
            config.currency = acct_ccy;
        }

        let ledger = PortfolioLedger::new(
            specs.clone(),
            config.initial_capital,
            config.currency.clone(),
            config.shorting_allowed,
            config.position_mode,
            config.hedged_margin_gross,
        )?;

        let has_funding = has_funding_events
            && specs.iter().any(|s| supports_funding(s.market))
            && config.funding_enabled;
        let has_swap = specs
            .iter()
            .any(|s| s.market == MarketKind::Mt5Cfd && s.cfd_swap_mode != 0 && s.cfd_swap_enabled)
            && config.swap_enabled;
        let has_t_plus_1 = specs.iter().any(is_t_plus_1);
        let has_delistings = specs.iter().any(|s| s.delisted_at_ns.is_some());
        let liquidation_possible = config.liquidation_enabled
            && ledger
                .capital_models
                .iter()
                .any(|&cm| cm != CapitalModel::Cash);
        let needs_interest_close = specs
            .iter()
            .zip(ledger.capital_models.iter())
            .any(|(s, &cm)| has_stock_margin_close_hook(s.market) && cm == CapitalModel::StockMargin);
        let use_mark_by_sym: Vec<bool> = specs
            .iter()
            .map(|s| supports_funding(s.market) && has_mark_prices)
            .collect();
        let volume_caps = specs
            .iter()
            .any(|s| s.volume_cap_pct.is_some_and(|v| v > 0.0));
        let has_cfd_margin_ccy = specs.iter().any(|s| !s.cfd_currency_margin.is_empty());
        let base_margin_ccy_by_sym: Vec<bool> = specs
            .iter()
            .map(|s| {
                let m = norm_ccy(&s.cfd_currency_margin);
                let b = norm_ccy(&s.cfd_currency_base);
                let p = norm_ccy(&s.currency);
                let a = norm_ccy(&config.currency);
                !m.is_empty() && m != a && m != p && !b.is_empty() && m == b
            })
            .collect();
        let has_explicit_margin_fx = vec![false; n_syms];

        Ok(Self {
            config,
            ledger,
            venue: SimulatedVenue::new(),
            hooks,
            cancel_flag,
            tick_aux: None,
            current_bar: -1,
            visible_bar: -1,
            event_ns: 0,
            warmup_mode: false,
            in_coarse_ohlc: false,
            event_quotes: vec![QuoteVal::from_single(0.0); n_syms],
            live_bids: vec![f64::NAN; n_syms],
            live_asks: vec![f64::NAN; n_syms],
            live_last: vec![f64::NAN; n_syms],
            live_mark: vec![f64::NAN; n_syms],
            live_index: vec![f64::NAN; n_syms],
            has_live_real_quote: vec![false; n_syms],
            tick_mark_index_warned: false,
            next_ca_idx: vec![0; n_syms],
            next_funding_idx: vec![0; n_syms],
            next_funding_ns: if has_funding {
                first_funding_ns
            } else {
                1i64 << 62
            },
            prev_session_id: vec![-1; n_syms],
            pending_liquidation_syms: HashSet::new(),
            last_trade_vol_ts: vec![i64::MIN; n_syms],
            trade_vol_avail: vec![0.0; n_syms],
            trade_vol_used: vec![0.0; n_syms],
            magnifier_vol_avail: None,
            magnifier_vol_used: 0.0,
            warmup_stash: None,
            margin_interest_charged_bar: -1,
            margin_interest_charged_session: -1,
            has_funding,
            has_swap,
            has_t_plus_1,
            has_ca: has_corporate_actions,
            has_delistings,
            liquidation_possible,
            needs_interest_close,
            use_mark_by_sym,
            volume_caps,
            has_cfd_margin_ccy,
            base_margin_ccy_by_sym,
            has_explicit_margin_fx,
            fills: Vec::new(),
            trades: Vec::new(),
            ledger_entries: Vec::new(),
            warnings: Vec::new(),
            pending_callbacks: Vec::new(),
            parquet_sink: None,
            streamed_tables_dir: None,
            fills_total: 0,
            orders_total: 0,
            trades_total: 0,
            ledger_total: 0,
            history_buf: RollingHistoryBuffer::new(n_syms, 2048),
            stream_indicators: StreamingIndicatorEngine::new(n_syms),
            bar_aggregators: Vec::new(),
            timers: Vec::new(),
            fx_cache: vec![1.0; n_syms],
            tax_fx_cache: vec![1.0; n_syms],
            margin_fx_cache: vec![1.0; n_syms],
            ticks_processed: 0,
            callbacks_dispatched: 0,
            reentry_depth: 0,
        })
    }

    pub fn set_tick_aux(&mut self, aux: TickAuxData) {
        if aux.has_ca() {
            self.has_ca = true;
        }
        if aux.has_mark() {
            for (s, sp) in self.ledger.specs.iter().enumerate() {
                if supports_funding(sp.market)
                    && aux.mark_events.get(s).is_some_and(|v| !v.is_empty())
                {
                    self.use_mark_by_sym[s] = true;
                }
            }
        }
        if aux.has_funding()
            && self.config.funding_enabled
            && self.ledger.specs.iter().any(|s| supports_funding(s.market))
        {
            self.has_funding = true;
            self.next_funding_ns = aux.first_funding_ns();
        }
        self.tick_aux = Some(aux);
    }

    pub fn clear_timers(&mut self) {
        self.timers.clear();
    }

    pub fn enable_parquet_sink(&mut self, dir: std::path::PathBuf) -> Result<(), String> {
        self.streamed_tables_dir = Some(dir.to_string_lossy().to_string());
        self.parquet_sink = Some(StreamingParquetSink::create(dir)?);
        self.venue.set_streaming_orders(true);
        Ok(())
    }

    pub fn add_bar_aggregator(
        &mut self,
        timeframe_rank: u16,
        interval_ns: i64,
        basis: QuotePriceBasis,
    ) {
        self.bar_aggregators.push((
            timeframe_rank,
            BarAggregator::new(self.ledger.specs.len(), interval_ns, basis),
        ));
    }

    pub fn schedule_timer(&mut self, timer_id: u32, interval_ns: i64, first_fire_ns: i64) {
        if interval_ns > 0 {
            self.timers.push((timer_id, interval_ns, first_fire_ns));
        }
    }

    /// Update latest closed-bar mark / index reference prices (used by `CRYPTO_PERP` Tick mode).
    pub fn set_reference_prices(&mut self, sym_idx: usize, mark: Option<f64>, index: Option<f64>) {
        if sym_idx >= self.ledger.specs.len() {
            return;
        }
        if let Some(m) = mark {
            if m.is_finite() && m > 0.0 {
                self.live_mark[sym_idx] = m;
            }
        }
        if let Some(ix) = index {
            if ix.is_finite() && ix > 0.0 {
                self.live_index[sym_idx] = ix;
            }
        }
    }

    /// Record a clear warning once when `CRYPTO_PERP` Tick/Intrabar-Tick uses `mark`/`index` stop trigger
    /// without a causal mark/index event stream.
    pub(crate) fn maybe_warn_tick_mark_index_trigger(&mut self, sym_idx: usize, basis: TriggerBasis) {
        if self.tick_mark_index_warned
            || basis == TriggerBasis::Last
            || self.ledger.specs[sym_idx].market != MarketKind::CryptoPerp
        {
            return;
        }
        let has_aux_stream = self.tick_aux.as_ref().is_some_and(|aux| match basis {
            TriggerBasis::Mark => aux.mark_events.get(sym_idx).is_some_and(|v| !v.is_empty()),
            TriggerBasis::Index => aux.index_events.get(sym_idx).is_some_and(|v| !v.is_empty()),
            TriggerBasis::Last => true,
        });
        if has_aux_stream {
            return;
        }
        self.tick_mark_index_warned = true;
        let basis_label = match basis {
            TriggerBasis::Mark => "mark",
            TriggerBasis::Index => "index",
            TriggerBasis::Last => "last",
        };
        let has_ref = match basis {
            TriggerBasis::Mark => {
                self.live_mark[sym_idx].is_finite() && self.live_mark[sym_idx] > 0.0
            }
            TriggerBasis::Index => {
                self.live_index[sym_idx].is_finite() && self.live_index[sym_idx] > 0.0
            }
            TriggerBasis::Last => true,
        };
        let detail = if has_ref {
            format!(
                "Tick-level {basis_label} stream is unavailable for CRYPTO_PERP; using latest closed bar {basis_label} series for stop triggers."
            )
        } else {
            format!(
                "Tick-level {basis_label} stream is unavailable for CRYPTO_PERP and no closed bar {basis_label} reference was supplied; falling back to live tick price."
            )
        };
        self.warnings.push(WarningRs {
            code: "tick_stop_trigger_bar_fallback".to_string(),
            severity: "warning".to_string(),
            symbol: Some(self.ledger.specs[sym_idx].symbol.clone()),
            bar: if self.current_bar >= 0 {
                Some(self.current_bar)
            } else {
                None
            },
            time_ms: Some(self.event_ns / 1_000_000),
            stale_trading_days: None,
            deficit: None,
            stop_first: None,
            joint_extremes: None,
            hedged_ohlc_ambiguity: None,
            message: detail,
        });
    }

    pub fn day_iso(ord: i32) -> String {
        iso_from_ordinal(ord)
    }
}
