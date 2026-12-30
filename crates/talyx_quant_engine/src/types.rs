//! Core data structures, enums, and 40-byte aligned mmap records for the TALYX Quant Rust engine.
use serde::{Deserialize, Serialize};

pub const DAY_NS: i64 = 86_400_000_000_000;
pub const HOUR_NS: i64 = 3_600_000_000_000;
pub const ABI_VERSION: u32 = 2;
pub const MAX_SAME_TS_REENTRY_DEPTH: u32 = 32;
pub const CANCEL_CHECK_STRIDE: u64 = 16_384;
pub const PARQUET_BATCH_SIZE: usize = 65_536;

/// 40-byte aligned tick record for zero-copy read-only `mmap` sharing across multi-process sweeps.
#[repr(C, align(8))]
#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub struct TickRecord {
    pub ts_ns: i64,      // 8 bytes (offset 0)
    pub price_a: f64,    // 8 bytes (offset 8): bid (quote) or price (trade)
    pub price_b: f64,    // 8 bytes (offset 16): ask (quote) or size (trade)
    pub aux: f32,        // 4 bytes (offset 24): bid_size (quote) or side (+1/-1/0 trade)
    pub aux_b: f32,      // 4 bytes (offset 28): ask_size (quote) or 0.0 (trade)
    pub symbol_idx: u16, // 2 bytes (offset 32)
    pub kind: u8,        // 1 byte  (offset 34): 0 = Quote, 1 = Trade
    pub flags: u8,       // 1 byte  (offset 35)
    pub _pad: u32,       // 4 bytes (offset 36): explicit zero padding
}

const _: () = {
    assert!(std::mem::size_of::<TickRecord>() == 40);
    assert!(std::mem::align_of::<TickRecord>() == 8);
};

/// 64-byte header preceding `TickRecord` slices in mmap tick files.
#[repr(C, align(64))]
#[derive(Clone, Copy, Debug)]
pub struct MmapHeader64 {
    pub magic: [u8; 8],     // b"TLXMMAP2"
    pub version: u32,       // 2
    pub record_kind: u32,   // 0 = Quote, 1 = Trade, 2 = Mixed
    pub record_count: u64,
    pub min_ts_ns: i64,
    pub max_ts_ns: i64,
    pub n_symbols: u32,
    pub record_size: u32,   // size_of::<TickRecord>() == 40
    pub _pad: [u32; 4],
}

const _: () = {
    assert!(std::mem::size_of::<MmapHeader64>() == 64);
    assert!(std::mem::align_of::<MmapHeader64>() == 64);
};

pub const MMAP_MAGIC: [u8; 8] = *b"TLXMMAP2";
pub const MMAP_VERSION: u32 = 2;

#[repr(i8)]
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum OrderSide {
    Buy = 1,
    Sell = -1,
}

impl OrderSide {
    #[inline]
    pub fn from_i32(v: i32) -> Option<Self> {
        match v {
            1 => Some(Self::Buy),
            -1 => Some(Self::Sell),
            _ => None,
        }
    }

    #[inline]
    pub fn sign(self) -> f64 {
        match self {
            Self::Buy => 1.0,
            Self::Sell => -1.0,
        }
    }

    #[inline]
    pub fn opposite(self) -> Self {
        match self {
            Self::Buy => Self::Sell,
            Self::Sell => Self::Buy,
        }
    }
}

#[repr(i8)]
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum PositionSide {
    Net = 0,
    Long = 1,
    Short = -1,
}

impl PositionSide {
    #[inline]
    pub fn from_i32(v: i32) -> Self {
        match v {
            1 => Self::Long,
            -1 => Self::Short,
            _ => Self::Net,
        }
    }
}

#[repr(u8)]
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum PositionMode {
    Net = 0,
    DualSide = 1,
    Ticket = 2,
}

impl PositionMode {
    pub fn parse(s: &str) -> Result<Self, String> {
        match s.trim().to_ascii_lowercase().as_str() {
            "" | "net" => Ok(Self::Net),
            "dual_side" | "dualside" | "hedge" => Ok(Self::DualSide),
            "ticket" | "hedged_ticket" => Ok(Self::Ticket),
            other => Err(format!("Unsupported position_mode: {other:?}")),
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            Self::Net => "net",
            Self::DualSide => "dual_side",
            Self::Ticket => "ticket",
        }
    }
}

#[repr(u8)]
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum OrderType {
    Market = 1,
    Limit = 2,
    StopMarket = 3,
    TakeProfit = 4,
    StopLimit = 5,
    TrailingStop = 6,
}

impl OrderType {
    #[inline]
    pub fn from_i32(v: i32) -> Option<Self> {
        match v {
            1 => Some(Self::Market),
            2 => Some(Self::Limit),
            3 => Some(Self::StopMarket),
            4 => Some(Self::TakeProfit),
            5 => Some(Self::StopLimit),
            6 => Some(Self::TrailingStop),
            _ => None,
        }
    }

    pub fn label(self) -> &'static str {
        match self {
            Self::Market => "Market",
            Self::Limit => "Limit",
            Self::StopMarket => "Stop market",
            Self::TakeProfit => "Take profit",
            Self::StopLimit => "Stop limit",
            Self::TrailingStop => "Trailing stop",
        }
    }
}

#[repr(u8)]
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum OrderStatus {
    Pending = 0,
    Open = 1,
    Triggered = 2,
    Filled = 3,
    PartiallyFilled = 4,
    Cancelled = 5,
    Rejected = 6,
    Expired = 7,
    UnfilledAtEnd = 8,
}

impl OrderStatus {
    #[inline]
    pub fn is_terminal(self) -> bool {
        matches!(
            self,
            Self::Filled | Self::Cancelled | Self::Rejected | Self::Expired | Self::UnfilledAtEnd
        )
    }

    pub fn label(self) -> &'static str {
        match self {
            Self::Pending | Self::Open => "Open",
            Self::Triggered => "Triggered",
            Self::Filled => "Filled",
            Self::PartiallyFilled => "Partly filled",
            Self::Cancelled => "Canceled",
            Self::Rejected => "Rejected",
            Self::Expired => "Expired",
            Self::UnfilledAtEnd => "Unfilled at end",
        }
    }
}

#[repr(u8)]
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum TimeInForce {
    Gtc = 1,
    Gfd = 2,
    Ioc = 3,
}

impl TimeInForce {
    #[inline]
    pub fn from_i32(v: i32) -> Self {
        match v {
            2 => Self::Gfd,
            3 => Self::Ioc,
            _ => Self::Gtc,
        }
    }
}

#[repr(u8)]
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum TriggerBasis {
    Last = 0,
    Mark = 1,
    Index = 2,
}

impl TriggerBasis {
    #[inline]
    pub fn from_i32(v: i32) -> Self {
        match v {
            1 => Self::Mark,
            2 => Self::Index,
            _ => Self::Last,
        }
    }
}

#[repr(u8)]
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum CapitalModel {
    Cash = 0,
    MarginWallet = 1,
    StockMargin = 2,
}

impl CapitalModel {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Cash => "cash",
            Self::MarginWallet => "margin_wallet",
            Self::StockMargin => "stock_margin",
        }
    }
}

#[repr(u8)]
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum MarketKind {
    Cn = 0,
    Us = 1,
    Hk = 2,
    CryptoSpot = 3,
    CryptoPerp = 4,
    Fx = 5,
    Mt5Cfd = 6,
    Tw = 7,
}

impl MarketKind {
    pub fn parse(s: &str) -> Result<Self, String> {
        match s.trim().to_ascii_uppercase().as_str() {
            "CN" => Ok(Self::Cn),
            "US" => Ok(Self::Us),
            "HK" => Ok(Self::Hk),
            "TW" => Ok(Self::Tw),
            "CRYPTO_SPOT" => Ok(Self::CryptoSpot),
            "CRYPTO_PERP" => Ok(Self::CryptoPerp),
            "FX" => Ok(Self::Fx),
            "MT5_CFD" => Ok(Self::Mt5Cfd),
            other => Err(format!("Unsupported strategy market plugin: {other:?}")),
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            Self::Cn => "CN",
            Self::Us => "US",
            Self::Hk => "HK",
            Self::Tw => "TW",
            Self::CryptoSpot => "CRYPTO_SPOT",
            Self::CryptoPerp => "CRYPTO_PERP",
            Self::Fx => "FX",
            Self::Mt5Cfd => "MT5_CFD",
        }
    }
}

#[repr(u8)]
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum EventMode {
    Bars = 0,
    Quotes = 1,
    Trades = 2,
}

impl EventMode {
    pub fn parse(s: &str) -> Result<Self, String> {
        match s.trim().to_ascii_lowercase().as_str() {
            "" | "bars" => Ok(Self::Bars),
            "quotes" | "tick" | "ticks" => Ok(Self::Quotes),
            "trades" => Ok(Self::Trades),
            other => Err(format!("Unsupported event_mode: {other:?}")),
        }
    }
}

#[repr(u8)]
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum IntrabarMode {
    Ohlc = 0,
    Magnifier = 1,
    Tick = 2,
}

impl IntrabarMode {
    pub fn parse(s: &str) -> Result<Self, String> {
        match s.trim().to_ascii_lowercase().as_str() {
            "" | "ohlc" => Ok(Self::Ohlc),
            "magnifier" => Ok(Self::Magnifier),
            "tick" | "ticks" => Ok(Self::Tick),
            other => Err(format!("Unsupported intrabar mode: {other:?}")),
        }
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct TaxScheduleRow {
    pub start_ord: i32,
    pub end_ord: Option<i32>,
    pub buy_rate: f64,
    pub sell_rate: f64,
    pub has_rounding: bool,
    pub rounding_unit: Option<f64>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct TickBandRs {
    pub up_to: Option<f64>,
    pub increment: f64,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct TickSchedulePhaseRs {
    pub start_ord: Option<i32>,
    pub end_ord: Option<i32>,
    pub inclusive_upper: bool,
    pub bands: Vec<TickBandRs>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct InstrumentSpecRs {
    pub symbol: String,
    pub instrument_id: String,
    pub market: MarketKind,
    pub asset_class: String,
    pub currency: String,
    pub timezone: String,
    pub day_start: String,
    pub calendar_id: String,

    pub min_qty: f64,
    pub qty_step: f64,
    pub odd_lot_sell_only: bool,
    pub odd_lot_sell_all: bool,
    pub price_tick: f64,
    pub contract_multiplier: f64,

    pub board: String,
    pub spread_table: String,
    pub sell_after_trading_days: i32,
    pub tick_schedule: Vec<TickSchedulePhaseRs>,
    pub stamp_duty_enabled: bool,
    pub tax_rounding: Option<f64>,
    pub sector: String,
    pub delisted_at_ns: Option<i64>,

    pub leverage: f64,
    pub maintenance_margin_rate: f64,
    pub short_maintenance_rate: f64,
    pub liquidation_enabled: bool,

    pub maker_fee: f64,
    pub taker_fee: f64,
    pub commission_rate: f64,
    pub commission_per_share: f64,
    pub commission_min: f64,
    pub commission_max_rate: Option<f64>,
    pub half_spread_bps: f64,
    pub half_spread_abs: f64,
    pub slippage_bps: f64,
    pub impact_coeff: f64,
    pub volume_cap_pct: Option<f64>,
    pub limit_through_ticks: i32,
    pub borrow_rate_annual: f64,
    pub margin_interest_rate_annual: f64,

    pub tax_schedule: Vec<TaxScheduleRow>,
    pub tax_currency: String,

    // MT5 CFD fields
    pub commission_per_lot: f64,
    pub volume_max: f64,
    pub cfd_point: f64,
    pub cfd_tick_value: f64,
    pub cfd_tick_value_currency: String,
    pub cfd_margin_rate: f64,
    pub cfd_margin_initial: f64,
    pub cfd_margin_maintenance: f64,
    pub cfd_margin_hedged: f64,
    pub cfd_spread_points: f64,
    pub cfd_swap_mode: i32,
    pub cfd_swap_long: f64,
    pub cfd_swap_short: f64,
    pub cfd_swap_rollover_3days: i32,
    pub cfd_swap_enabled: bool,
    pub cfd_currency_base: String,
    pub cfd_currency_profit: String,
    pub cfd_currency_margin: String,
    pub cfd_calc_mode: i32,
    pub cfd_chart_mode: String,
}

impl Default for InstrumentSpecRs {
    fn default() -> Self {
        Self {
            symbol: String::new(),
            instrument_id: String::new(),
            market: MarketKind::Us,
            asset_class: "equity".to_string(),
            currency: "USD".to_string(),
            timezone: "UTC".to_string(),
            day_start: "00:00".to_string(),
            calendar_id: "24_7".to_string(),
            min_qty: 1.0,
            qty_step: 1.0,
            odd_lot_sell_only: false,
            odd_lot_sell_all: false,
            price_tick: 0.01,
            contract_multiplier: 1.0,
            board: "main".to_string(),
            spread_table: "01".to_string(),
            sell_after_trading_days: 0,
            tick_schedule: Vec::new(),
            stamp_duty_enabled: true,
            tax_rounding: None,
            sector: "Unknown".to_string(),
            delisted_at_ns: None,
            leverage: 1.0,
            maintenance_margin_rate: 0.005,
            short_maintenance_rate: 0.30,
            liquidation_enabled: true,
            maker_fee: 0.0,
            taker_fee: 0.0,
            commission_rate: 0.0,
            commission_per_share: 0.0,
            commission_min: 0.0,
            commission_max_rate: None,
            half_spread_bps: 0.0,
            half_spread_abs: -1.0,
            slippage_bps: 0.0,
            impact_coeff: 0.0,
            volume_cap_pct: None,
            limit_through_ticks: 0,
            borrow_rate_annual: 0.003,
            margin_interest_rate_annual: 0.06,
            tax_schedule: Vec::new(),
            tax_currency: String::new(),
            commission_per_lot: 0.0,
            volume_max: 0.0,
            cfd_point: 0.0,
            cfd_tick_value: 0.0,
            cfd_tick_value_currency: String::new(),
            cfd_margin_rate: 0.0,
            cfd_margin_initial: 0.0,
            cfd_margin_maintenance: 0.0,
            cfd_margin_hedged: 0.0,
            cfd_spread_points: 0.0,
            cfd_swap_mode: 0,
            cfd_swap_long: 0.0,
            cfd_swap_short: 0.0,
            cfd_swap_rollover_3days: 3,
            cfd_swap_enabled: true,
            cfd_currency_base: String::new(),
            cfd_currency_profit: String::new(),
            cfd_currency_margin: String::new(),
            cfd_calc_mode: 0,
            cfd_chart_mode: "bid".to_string(),
        }
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct OrderRs {
    pub order_id: u64,
    pub symbol_idx: usize,
    pub symbol: String,
    pub side: OrderSide,
    pub position_side: PositionSide,
    pub position_id: u64, // 0 = auto / unassigned; >0 = bound to specific position ticket
    pub order_type: OrderType,
    pub qty: f64,
    pub filled_qty: f64,
    pub limit_price: f64,
    pub trigger_price: f64,
    pub trail_offset: f64,
    pub trail_pct: f64,
    pub trail_anchor: f64,
    pub post_only: bool,
    pub tif: TimeInForce,
    pub reduce_only: bool,
    pub trigger_basis: TriggerBasis,
    pub status: OrderStatus,
    pub created_bar: i64,
    pub active_bar: i64,
    pub created_time_ns: i64,
    pub activate_time_ns: i64, // created_time_ns + latency_ns
    pub filled_bar: i64,
    pub filled_time_ns: i64,
    pub avg_fill_price: f64,
    pub tag: String,
    pub reason: String,
    pub oco_group: u64,
    pub parent_id: u64,
    pub stop_loss: f64,
    pub take_profit: f64,
    pub stop_limit_price: f64,
    pub stop_trigger_basis: TriggerBasis,
    pub is_strategy_risk_order: bool,
    pub fill_on_close: bool, // false = nextOpen, true = nextClose
    pub is_full_close: bool,
    pub is_delisting_exit: bool,
    pub is_liquidation: bool,
    pub converted_from_stop_limit: bool,
    pub accepted_notified: bool,
    #[serde(default)]
    pub rested_on_book: bool,
    #[serde(default)]
    pub requires_trade_through: bool,
    #[serde(default)]
    pub trade_through_ref_px: f64,
}

impl OrderRs {
    #[inline]
    pub fn remaining_qty(&self) -> f64 {
        (self.qty - self.filled_qty).max(0.0)
    }
}

fn default_one() -> f64 {
    1.0
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct FillRs {
    pub fill_id: u64,
    pub order_id: u64,
    pub position_id: u64,
    pub symbol_idx: usize,
    pub symbol: String,
    pub instrument_id: String,
    pub side: OrderSide,
    pub position_side: PositionSide,
    pub qty: f64,
    pub price: f64,
    pub base_price: f64,
    pub bar_idx: i64,
    pub bar_open_time_ns: i64,
    pub fill_time_ns: i64,
    pub fee: f64,
    pub tax: f64,
    pub spread_cost: f64,
    pub impact_cost: f64,
    pub tag: String,
    pub is_liquidation: bool,
    #[serde(default = "default_one")]
    pub fx_rate: f64,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct PositionRs {
    pub position_id: u64,
    pub symbol_idx: usize,
    pub symbol: String,
    pub position_side: PositionSide,
    pub qty: f64,
    pub avg_entry_price: f64,
    pub cost_basis: f64,
    pub trade_invested: f64,
    pub excursion_anchor: f64,
    pub sellable_qty: f64,
    pub locked_short_proceeds: f64,
    pub entry_bar: i64,
    pub entry_time_ns: i64,
    pub entry_bar_open_ns: i64,
    pub peak_qty: f64,
    pub mae: f64,
    pub mfe: f64,
    pub trade_fees: f64,
    pub trade_tax: f64,
    pub trade_spread: f64,
    pub trade_impact: f64,
    pub trade_funding: f64,
    pub trade_swap: f64,
    pub trade_borrow: f64,
    pub trade_dividends: f64,
    pub trade_cash_in_lieu: f64,
    pub trade_realized_partial: f64,
    pub last_valid_price: f64,
    pub last_valid_bar: i64,
    pub last_valid_fx: f64,
    pub stale_trading_days: i32,
    pub interest_halted: bool,
    pub interest_halted_warned: bool,
    pub entry_tag: String,
    pub sl_order_id: u64,
    pub tp_order_id: u64,
}

impl PositionRs {
    pub fn new(position_id: u64, symbol_idx: usize, symbol: String, position_side: PositionSide) -> Self {
        Self {
            position_id,
            symbol_idx,
            symbol,
            position_side,
            qty: 0.0,
            avg_entry_price: 0.0,
            cost_basis: 0.0,
            trade_invested: 0.0,
            excursion_anchor: 0.0,
            sellable_qty: 0.0,
            locked_short_proceeds: 0.0,
            entry_bar: -1,
            entry_time_ns: 0,
            entry_bar_open_ns: 0,
            peak_qty: 0.0,
            mae: 0.0,
            mfe: 0.0,
            trade_fees: 0.0,
            trade_tax: 0.0,
            trade_spread: 0.0,
            trade_impact: 0.0,
            trade_funding: 0.0,
            trade_swap: 0.0,
            trade_borrow: 0.0,
            trade_dividends: 0.0,
            trade_cash_in_lieu: 0.0,
            trade_realized_partial: 0.0,
            last_valid_price: 0.0,
            last_valid_bar: -1,
            last_valid_fx: 1.0,
            stale_trading_days: 0,
            interest_halted: false,
            interest_halted_warned: false,
            entry_tag: String::new(),
            sl_order_id: 0,
            tp_order_id: 0,
        }
    }

    pub fn reset_trade_state(&mut self) {
        self.qty = 0.0;
        self.avg_entry_price = 0.0;
        self.cost_basis = 0.0;
        self.trade_invested = 0.0;
        self.excursion_anchor = 0.0;
        self.sellable_qty = 0.0;
        self.locked_short_proceeds = 0.0;
        self.entry_bar = -1;
        self.entry_time_ns = 0;
        self.entry_bar_open_ns = 0;
        self.peak_qty = 0.0;
        self.mae = 0.0;
        self.mfe = 0.0;
        self.trade_fees = 0.0;
        self.trade_tax = 0.0;
        self.trade_spread = 0.0;
        self.trade_impact = 0.0;
        self.trade_funding = 0.0;
        self.trade_swap = 0.0;
        self.trade_borrow = 0.0;
        self.trade_dividends = 0.0;
        self.trade_cash_in_lieu = 0.0;
        self.trade_realized_partial = 0.0;
        self.entry_tag.clear();
        self.sl_order_id = 0;
        self.tp_order_id = 0;
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct TradeRecordRs {
    pub trade_id: u64,
    pub position_id: u64,
    pub symbol_idx: usize,
    pub symbol: String,
    pub instrument_id: String,
    pub side: String, // "Long" | "Short"
    pub entry_bar: i64,
    pub exit_bar: Option<i64>,
    pub entry_time_ns: i64,
    pub exit_time_ns: Option<i64>,
    pub entry_bar_open_ns: i64,
    pub exit_bar_open_ns: Option<i64>,
    pub entry_price: f64,
    pub exit_price: Option<f64>,
    pub mark_price: Option<f64>,
    pub qty: f64,
    pub pnl: f64,
    pub ret: Option<f64>,
    pub fees: f64,
    pub spread: f64,
    pub impact: f64,
    pub funding: f64,
    pub borrow: f64,
    pub dividends: f64,
    pub cash_in_lieu: f64,
    pub mae: f64,
    pub mfe: f64,
    pub bars: i64,
    pub days: f64,
    pub exit_by: String,
    pub swap: f64,
    pub tax: f64,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct LedgerEntryRs {
    pub time_ns: i64,
    pub bar_idx: i64,
    pub symbol_idx: usize,
    pub symbol: String,
    pub kind: String,
    pub amount: f64,
    pub currency: String,
    pub rate: f64,
    pub detail: String,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct CorporateActionRs {
    pub symbol_idx: usize,
    pub ex_date: String,
    pub ex_session_id: i32,
    pub ex_time_ns: i64,
    pub split_ratio: f64,
    pub cash_dividend: f64,
    pub dividend_factor: f64,
    pub source: String,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct FundingEventRs {
    pub symbol_idx: usize,
    pub time_ns: i64,
    pub rate: f64,
    pub mark_price: f64,
}

/// Causal FX update event for pure Tick / Trade mode (sorted by `time_ns` per symbol).
#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct FxEventRs {
    pub symbol_idx: usize,
    pub time_ns: i64,
    pub fx_rate: f64,
    pub tax_fx_rate: Option<f64>,
    pub margin_fx_rate: Option<f64>,
}

/// Per-instrument trading session open/close boundary for pure Tick / Trade mode.
#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct SessionBoundaryRs {
    pub symbol_idx: usize,
    pub time_ns: i64,
    pub session_id: i32,
    pub is_open: bool,
    pub interest_days: i32,
}

/// Causal mark / index reference price event for pure Tick / Trade mode (sorted by `time_ns` per symbol).
#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct RefPriceEventRs {
    pub symbol_idx: usize,
    pub time_ns: i64,
    pub price: f64,
}

/// Optional auxiliary accounting & lifecycle event tables for pure Tick / Trade mode.
#[derive(Clone, Debug, Default)]
pub struct TickAuxData {
    pub fx_events: Vec<Vec<FxEventRs>>,
    pub funding_events: Vec<Vec<FundingEventRs>>,
    pub corporate_actions: Vec<Vec<CorporateActionRs>>,
    pub session_boundaries: Vec<Vec<SessionBoundaryRs>>,
    pub mark_events: Vec<Vec<RefPriceEventRs>>,
    pub index_events: Vec<Vec<RefPriceEventRs>>,
}

impl TickAuxData {
    pub fn empty(n_syms: usize) -> Self {
        Self {
            fx_events: vec![Vec::new(); n_syms],
            funding_events: vec![Vec::new(); n_syms],
            corporate_actions: vec![Vec::new(); n_syms],
            session_boundaries: vec![Vec::new(); n_syms],
            mark_events: vec![Vec::new(); n_syms],
            index_events: vec![Vec::new(); n_syms],
        }
    }

    pub fn has_fx(&self) -> bool {
        self.fx_events.iter().any(|v| !v.is_empty())
    }

    pub fn has_funding(&self) -> bool {
        self.funding_events.iter().any(|v| !v.is_empty())
    }

    pub fn has_ca(&self) -> bool {
        self.corporate_actions.iter().any(|v| !v.is_empty())
    }

    pub fn has_session_boundaries(&self) -> bool {
        self.session_boundaries.iter().any(|v| !v.is_empty())
    }

    pub fn has_mark(&self) -> bool {
        self.mark_events.iter().any(|v| !v.is_empty())
    }

    pub fn has_index(&self) -> bool {
        self.index_events.iter().any(|v| !v.is_empty())
    }

    pub fn first_funding_ns(&self) -> i64 {
        self.funding_events
            .iter()
            .filter_map(|v| v.first().map(|e| e.time_ns))
            .min()
            .unwrap_or(1i64 << 62)
    }
}

/// Canonical order submission request replacing 24–32 positional parameters across lib/engine/venue.
#[derive(Clone, Debug)]
pub struct OrderRequest {
    pub symbol_idx: usize,
    pub side: OrderSide,
    pub order_type: OrderType,
    pub qty: f64,
    pub limit_price: f64,
    pub trigger_price: f64,
    pub trail_offset: f64,
    pub trail_pct: f64,
    pub post_only: bool,
    pub tif: TimeInForce,
    pub reduce_only: bool,
    pub trigger_basis: TriggerBasis,
    pub position_side: PositionSide,
    pub position_id: u64,
    pub tag: String,
    pub oco_group: u64,
    pub parent_id: u64,
    pub stop_loss: f64,
    pub take_profit: f64,
    pub stop_limit_price: f64,
    pub stop_trigger_basis: TriggerBasis,
    pub is_strategy_risk_order: bool,
    pub fill_on_close: bool,
    pub is_full_close: bool,
    pub is_delisting_exit: bool,
    pub is_liquidation: bool,
    pub allow_same_bar_phase2: bool,
    pub immediate_direct: bool,
}

impl OrderRequest {
    pub fn new(symbol_idx: usize, side: OrderSide, order_type: OrderType, qty: f64) -> Self {
        Self {
            symbol_idx,
            side,
            order_type,
            qty,
            limit_price: 0.0,
            trigger_price: 0.0,
            trail_offset: 0.0,
            trail_pct: 0.0,
            post_only: false,
            tif: TimeInForce::Gtc,
            reduce_only: false,
            trigger_basis: TriggerBasis::Last,
            position_side: PositionSide::Net,
            position_id: 0,
            tag: String::new(),
            oco_group: 0,
            parent_id: 0,
            stop_loss: 0.0,
            take_profit: 0.0,
            stop_limit_price: 0.0,
            stop_trigger_basis: TriggerBasis::Last,
            is_strategy_risk_order: false,
            fill_on_close: false,
            is_full_close: false,
            is_delisting_exit: false,
            is_liquidation: false,
            allow_same_bar_phase2: false,
            immediate_direct: false,
        }
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct WarningRs {
    pub code: String,
    pub severity: String,
    pub symbol: Option<String>,
    pub bar: Option<i64>,
    pub time_ms: Option<i64>,
    pub stale_trading_days: Option<i32>,
    pub deficit: Option<f64>,
    pub stop_first: Option<u64>,
    pub joint_extremes: Option<u64>,
    pub hedged_ohlc_ambiguity: Option<u64>,
    pub message: String,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct EngineConfigRs {
    pub initial_capital: f64,
    pub currency: String,
    pub fill_on_close: bool,
    pub shorting_allowed: bool,
    pub max_position: f64,
    pub cost_multiple: f64,
    pub funding_enabled: bool,
    pub swap_enabled: bool,
    pub liquidation_enabled: bool,
    pub annualization: i32,
    pub lightweight: bool,
    pub exit_at_end: bool,
    pub trade_from_bar: usize,
    pub default_trigger_basis: TriggerBasis,
    pub event_mode: EventMode,
    pub intrabar_mode: IntrabarMode,
    pub position_mode: PositionMode,
    pub latency_ns: i64,
    pub throttle_ns: i64,
    pub min_price_delta: f64,
    pub min_trade_size: f64,
    pub hedged_margin_gross: bool,
    pub max_reentry_depth: u32,
}

impl Default for EngineConfigRs {
    fn default() -> Self {
        Self {
            initial_capital: 100_000.0,
            currency: "USD".to_string(),
            fill_on_close: false,
            shorting_allowed: true,
            max_position: 1.0,
            cost_multiple: 1.0,
            funding_enabled: true,
            swap_enabled: true,
            liquidation_enabled: true,
            annualization: 252,
            lightweight: false,
            exit_at_end: false,
            trade_from_bar: 0,
            default_trigger_basis: TriggerBasis::Last,
            event_mode: EventMode::Bars,
            intrabar_mode: IntrabarMode::Ohlc,
            position_mode: PositionMode::Net,
            latency_ns: 0,
            throttle_ns: 0,
            min_price_delta: 0.0,
            min_trade_size: 0.0,
            hedged_margin_gross: false,
            max_reentry_depth: MAX_SAME_TS_REENTRY_DEPTH,
        }
    }
}

fn default_neg1_i64() -> i64 {
    -1
}

fn default_neg1_i32() -> i32 {
    -1
}

/// Serializable state snapshot for continuous carried-position Walk-Forward handoff.
#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct PortfolioSnapshot {
    pub cash: f64,
    pub currency: String,
    pub position_mode: PositionMode,
    pub bankrupt: bool,
    pub bankruptcy_deficit: f64,
    pub bankrupt_bar: Option<i64>,
    pub positions: Vec<PositionRs>,
    pub protective_orders: Vec<OrderRs>,
    pub next_order_id: u64,
    pub next_fill_id: u64,
    pub next_trade_id: u64,
    pub next_oco_id: u64,
    pub next_position_id: u64,
    pub next_ca_idx: Vec<usize>,
    pub next_funding_idx: Vec<usize>,
    pub prev_session_id: Vec<i32>,
    #[serde(default)]
    pub pending_liquidation_syms: Vec<usize>,
    pub total_fees: f64,
    pub total_tax: f64,
    pub total_spread: f64,
    pub total_impact: f64,
    pub total_funding: f64,
    pub total_swap: f64,
    pub total_borrow: f64,
    pub total_margin_interest: f64,
    pub total_traded_notional: f64,
    #[serde(default)]
    pub peak_bar_equity: f64,
    #[serde(default)]
    pub intraday_max_dd: f64,
    #[serde(default)]
    pub intraday_peak_gross: f64,
    #[serde(default)]
    pub intraday_peak_net_abs: f64,
    #[serde(default)]
    pub intraday_peak_margin: f64,
    #[serde(default)]
    pub intraday_peak_maint_margin: f64,
    #[serde(default = "default_neg1_i64")]
    pub margin_interest_charged_bar: i64,
    #[serde(default = "default_neg1_i32")]
    pub margin_interest_charged_session: i32,
    #[serde(default)]
    pub tax_notes: Vec<(u64, i32, f64, f64)>,
}
