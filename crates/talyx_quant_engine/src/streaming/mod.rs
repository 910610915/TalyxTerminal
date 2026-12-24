//! Reusable streaming primitives shared between backtesting and live trading:
//! - `BarAggregator` (sparse empty-interval bars with real mean spread & buy/sell volume)
//! - `RollingHistoryBuffer` (O(1) ring buffer for bar & tick/trade history)
//! - `StreamingIndicatorEngine` (O(1) causal incremental indicators)

pub mod aggregator;
pub mod history;
pub mod indicators;

pub use aggregator::{AggregatedBar, BarAggregator, QuotePriceBasis};
pub use history::{HistorySample, RollingHistoryBuffer};
pub use indicators::StreamingIndicatorEngine;
