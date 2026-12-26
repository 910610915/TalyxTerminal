//! Component 1: `EventClock` — multi-stream time-ordered merge, 65,536-row Parquet streaming,
//! 40-byte aligned read-only `mmap`, Rust-side callback throttling, and atomic cancellation.
use std::cmp::Ordering;
use std::collections::BinaryHeap;
use std::fs::{File, OpenOptions};
use std::io::{BufWriter, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering as AtomicOrdering};
use std::sync::Arc;

use arrow_array::cast::AsArray;
use arrow_array::types::{
    Float32Type, Float64Type, Int32Type, Int64Type, Int8Type, TimestampMicrosecondType,
    TimestampMillisecondType, TimestampNanosecondType, TimestampSecondType, UInt16Type,
    UInt32Type, UInt64Type,
};
use arrow_array::{Array, RecordBatch};
use arrow_schema::DataType;
use memmap2::Mmap;
use parquet::arrow::arrow_reader::ParquetRecordBatchReaderBuilder;

use crate::types::{
    CorporateActionRs, MmapHeader64, TickRecord, MMAP_MAGIC, MMAP_VERSION, PARQUET_BATCH_SIZE,
};

/// Unified market event stream (reserves `BookSnapshot` slot for future Phase 4 lightweight L2).
#[derive(Clone, Debug)]
pub enum MarketEvent {
    FxUpdate {
        ts_ns: i64,
        symbol_idx: usize,
        fx_rate: f64,
        tax_fx_rate: Option<f64>,
        margin_fx_rate: Option<f64>,
    },
    SessionOpen {
        ts_ns: i64,
        symbol_idx: usize,
        session_id: i32,
    },
    CorporateAction {
        ts_ns: i64,
        symbol_idx: usize,
        action: CorporateActionRs,
    },
    MarkPrice {
        ts_ns: i64,
        symbol_idx: usize,
        price: f64,
    },
    IndexPrice {
        ts_ns: i64,
        symbol_idx: usize,
        price: f64,
    },
    Funding {
        ts_ns: i64,
        symbol_idx: usize,
        rate: f64,
        mark_price: f64,
    },
    MagnifierBar {
        ts_ns: i64, // bar close_time_ns
        open_ns: i64,
        symbol_idx: usize,
        open: f64,
        high: f64,
        low: f64,
        close: f64,
        volume: f64,
    },
    QuoteTick {
        ts_ns: i64,
        symbol_idx: usize,
        bid: f64,
        ask: f64,
        bid_size: f64,
        ask_size: f64,
    },
    TradeTick {
        ts_ns: i64,
        symbol_idx: usize,
        price: f64,
        size: f64,
        side: i8,
    },
    /// Reserved slot for future lightweight L2 depth (not active in Phase 1).
    #[allow(dead_code)]
    BookSnapshot {
        ts_ns: i64,
        symbol_idx: usize,
    },
    Delisting {
        ts_ns: i64,
        symbol_idx: usize,
    },
    SessionClose {
        ts_ns: i64,
        symbol_idx: usize,
        session_id: i32,
        interest_days: i32,
    },
    /// Completed bar strictly emitted at `close_time_ns` (prevents lookahead on higher timeframes).
    BarClose {
        ts_ns: i64, // close_time_ns
        open_ns: i64,
        symbol_idx: usize,
        timeframe_rank: u16, // lower TF = smaller rank -> fires before higher TF on same timestamp
        open: f64,
        high: f64,
        low: f64,
        close: f64,
        volume: f64,
    },
    Timer {
        ts_ns: i64,
        timer_id: u32,
    },
}

impl MarketEvent {
    #[inline]
    pub fn ts_ns(&self) -> i64 {
        match self {
            Self::FxUpdate { ts_ns, .. }
            | Self::SessionOpen { ts_ns, .. }
            | Self::CorporateAction { ts_ns, .. }
            | Self::MarkPrice { ts_ns, .. }
            | Self::IndexPrice { ts_ns, .. }
            | Self::Funding { ts_ns, .. }
            | Self::MagnifierBar { ts_ns, .. }
            | Self::QuoteTick { ts_ns, .. }
            | Self::TradeTick { ts_ns, .. }
            | Self::BookSnapshot { ts_ns, .. }
            | Self::Delisting { ts_ns, .. }
            | Self::SessionClose { ts_ns, .. }
            | Self::BarClose { ts_ns, .. }
            | Self::Timer { ts_ns, .. } => *ts_ns,
        }
    }

    /// Fixed same-timestamp priority order (lower fires first):
    /// 0: Accounting pre-tick (FxUpdate -> SessionOpen -> CorporateAction -> MarkPrice -> IndexPrice -> Funding)
    /// 1: MagnifierBar -> 2: QuoteTick -> 3: TradeTick -> 4: BookSnapshot
    /// 5: Delisting -> 6: SessionClose -> 10+rank: BarClose -> 1000: Timer
    #[inline]
    pub fn priority(&self) -> u16 {
        match self {
            Self::FxUpdate { .. }
            | Self::SessionOpen { .. }
            | Self::CorporateAction { .. }
            | Self::MarkPrice { .. }
            | Self::IndexPrice { .. }
            | Self::Funding { .. } => 0,
            Self::MagnifierBar { .. } => 1,
            Self::QuoteTick { .. } => 2,
            Self::TradeTick { .. } => 3,
            Self::BookSnapshot { .. } => 4,
            Self::Delisting { .. } => 5,
            Self::SessionClose { .. } => 6,
            Self::BarClose { timeframe_rank, .. } => 10 + *timeframe_rank,
            Self::Timer { .. } => 1000,
        }
    }

    #[inline]
    pub fn sub_priority(&self) -> u8 {
        match self {
            Self::FxUpdate { .. } => 0,
            Self::SessionOpen { .. } => 1,
            Self::CorporateAction { .. } => 2,
            Self::MarkPrice { .. } => 3,
            Self::IndexPrice { .. } => 4,
            Self::Funding { .. } => 5,
            _ => 0,
        }
    }
}

/// Atomic cancellation token checked every `CANCEL_CHECK_STRIDE` (16,384) ticks.
#[derive(Clone, Default)]
pub struct CancelFlag {
    inner: Arc<AtomicBool>,
}

impl CancelFlag {
    pub fn new() -> Self {
        Self {
            inner: Arc::new(AtomicBool::new(false)),
        }
    }

    #[inline]
    pub fn cancel(&self) {
        self.inner.store(true, AtomicOrdering::Release);
    }

    #[inline]
    pub fn reset(&self) {
        self.inner.store(false, AtomicOrdering::Release);
    }

    #[inline]
    pub fn is_cancelled(&self) -> bool {
        self.inner.load(AtomicOrdering::Acquire)
    }
}

/// Lightweight Rust-side callback throttle (filters Python callback ONLY; matching eats 100% ticks).
#[derive(Clone, Debug)]
pub struct ThrottleFilter {
    pub throttle_ns: i64,
    pub min_price_delta: f64,
    pub min_trade_size: f64,
    last_cb_ts: Vec<i64>,
    last_cb_px: Vec<f64>,
}

impl ThrottleFilter {
    pub fn new(n_symbols: usize, throttle_ns: i64, min_price_delta: f64, min_trade_size: f64) -> Self {
        Self {
            throttle_ns: throttle_ns.max(0),
            min_price_delta: min_price_delta.max(0.0),
            min_trade_size: min_trade_size.max(0.0),
            last_cb_ts: vec![i64::MIN; n_symbols.max(1)],
            last_cb_px: vec![f64::NAN; n_symbols.max(1)],
        }
    }

    #[inline]
    pub fn is_active(&self) -> bool {
        self.throttle_ns > 0 || self.min_price_delta > 0.0 || self.min_trade_size > 0.0
    }

    #[inline]
    pub fn should_dispatch(&mut self, sym_idx: usize, ts_ns: i64, ref_price: f64, trade_size: f64) -> bool {
        if !self.is_active() {
            return true;
        }
        if sym_idx >= self.last_cb_ts.len() {
            self.last_cb_ts.resize(sym_idx + 1, i64::MIN);
            self.last_cb_px.resize(sym_idx + 1, f64::NAN);
        }
        if self.min_trade_size > 0.0 && trade_size < self.min_trade_size {
            return false;
        }
        let last_t = self.last_cb_ts[sym_idx];
        let last_p = self.last_cb_px[sym_idx];
        let time_ok = self.throttle_ns <= 0 || last_t == i64::MIN || (ts_ns - last_t) >= self.throttle_ns;
        let price_ok =
            self.min_price_delta <= 0.0 || !last_p.is_finite() || (ref_price - last_p).abs() >= self.min_price_delta;
        if time_ok && price_ok {
            self.last_cb_ts[sym_idx] = ts_ns;
            self.last_cb_px[sym_idx] = ref_price;
            true
        } else {
            false
        }
    }
}

// ── Parquet Streaming Reader (65,536-row chunks) ──────────────────────────────

#[inline]
fn epoch_int_scale(name: &str, sample_abs: u128) -> i64 {
    if !matches!(name, "time" | "timestamp" | "ts") || sample_abs == 0 {
        return 1;
    }
    if sample_abs < 100_000_000_000 {
        // Epoch seconds (< 1e11)
        1_000_000_000
    } else if sample_abs < 100_000_000_000_000 {
        // Epoch milliseconds (1e11 .. 1e14)
        1_000_000
    } else if sample_abs < 100_000_000_000_000_000 {
        // Epoch microseconds (1e14 .. 1e17)
        1_000
    } else {
        // Epoch nanoseconds (>= 1e17)
        1
    }
}

fn extract_ts_ns_col(batch: &RecordBatch) -> Result<Vec<i64>, String> {
    let schema = batch.schema();
    let col_idx = schema
        .index_of("ts_ns")
        .or_else(|_| schema.index_of("time_ns"))
        .or_else(|_| schema.index_of("timestamp_ns"))
        .or_else(|_| schema.index_of("time"))
        .or_else(|_| schema.index_of("timestamp"))
        .or_else(|_| schema.index_of("ts"))
        .map_err(|_| "Parquet tick file missing timestamp column (ts_ns / time / timestamp)".to_string())?;
    let col = batch.column(col_idx);
    let col_name = schema.field(col_idx).name().as_str();
    if col.null_count() > 0 {
        return Err(format!(
            "Parquet tick file contains {} null timestamp value(s) in column '{col_name}'",
            col.null_count()
        ));
    }
    let n = batch.num_rows();
    let mut out = Vec::with_capacity(n);
    match col.data_type() {
        DataType::Int64 => {
            let arr = col.as_primitive::<Int64Type>();
            let sample = (0..n)
                .find_map(|i| (!arr.is_null(i) && arr.value(i) != 0).then(|| arr.value(i)))
                .unwrap_or(0);
            let scale = epoch_int_scale(col_name, sample.unsigned_abs() as u128);
            for i in 0..n {
                if arr.is_null(i) {
                    return Err(format!(
                        "Parquet tick file contains null timestamp at row {i} in column '{col_name}'"
                    ));
                }
                out.push(arr.value(i).saturating_mul(scale));
            }
        }
        DataType::UInt64 => {
            let arr = col.as_primitive::<UInt64Type>();
            let sample = (0..n)
                .find_map(|i| (!arr.is_null(i) && arr.value(i) != 0).then(|| arr.value(i)))
                .unwrap_or(0);
            let scale = epoch_int_scale(col_name, sample as u128);
            for i in 0..n {
                if arr.is_null(i) {
                    return Err(format!(
                        "Parquet tick file contains null timestamp at row {i} in column '{col_name}'"
                    ));
                }
                let raw_i64 = i64::try_from(arr.value(i))
                    .map_err(|_| format!("Timestamp overflow in UInt64 column '{col_name}' at row {i}"))?;
                out.push(raw_i64.saturating_mul(scale));
            }
        }
        DataType::Timestamp(arrow_schema::TimeUnit::Nanosecond, _) => {
            let arr = col.as_primitive::<TimestampNanosecondType>();
            for i in 0..n {
                if arr.is_null(i) {
                    return Err(format!(
                        "Parquet tick file contains null timestamp at row {i} in column '{col_name}'"
                    ));
                }
                out.push(arr.value(i));
            }
        }
        DataType::Timestamp(arrow_schema::TimeUnit::Microsecond, _) => {
            let arr = col.as_primitive::<TimestampMicrosecondType>();
            for i in 0..n {
                if arr.is_null(i) {
                    return Err(format!(
                        "Parquet tick file contains null timestamp at row {i} in column '{col_name}'"
                    ));
                }
                out.push(arr.value(i).saturating_mul(1_000));
            }
        }
        DataType::Timestamp(arrow_schema::TimeUnit::Millisecond, _) => {
            let arr = col.as_primitive::<TimestampMillisecondType>();
            for i in 0..n {
                if arr.is_null(i) {
                    return Err(format!(
                        "Parquet tick file contains null timestamp at row {i} in column '{col_name}'"
                    ));
                }
                out.push(arr.value(i).saturating_mul(1_000_000));
            }
        }
        DataType::Timestamp(arrow_schema::TimeUnit::Second, _) => {
            let arr = col.as_primitive::<TimestampSecondType>();
            for i in 0..n {
                if arr.is_null(i) {
                    return Err(format!(
                        "Parquet tick file contains null timestamp at row {i} in column '{col_name}'"
                    ));
                }
                out.push(arr.value(i).saturating_mul(1_000_000_000));
            }
        }
        dt => return Err(format!("Unsupported timestamp column type: {dt:?}")),
    }
    Ok(out)
}

fn extract_f64_col_opt(batch: &RecordBatch, candidates: &[&str]) -> Option<Vec<f64>> {
    let schema = batch.schema();
    let col_idx = candidates.iter().find_map(|name| schema.index_of(name).ok())?;
    let col = batch.column(col_idx);
    let n = batch.num_rows();
    let mut out = Vec::with_capacity(n);
    match col.data_type() {
        DataType::Float64 => {
            let arr = col.as_primitive::<Float64Type>();
            for i in 0..n {
                out.push(if arr.is_null(i) { f64::NAN } else { arr.value(i) });
            }
        }
        DataType::Float32 => {
            let arr = col.as_primitive::<Float32Type>();
            for i in 0..n {
                out.push(if arr.is_null(i) {
                    f64::NAN
                } else {
                    arr.value(i) as f64
                });
            }
        }
        DataType::Int64 => {
            let arr = col.as_primitive::<Int64Type>();
            for i in 0..n {
                out.push(if arr.is_null(i) {
                    f64::NAN
                } else {
                    arr.value(i) as f64
                });
            }
        }
        _ => return None,
    }
    Some(out)
}

fn extract_side_col_opt(batch: &RecordBatch) -> Option<Vec<f32>> {
    let schema = batch.schema();
    let col_idx = schema.index_of("side").ok()?;
    let col = batch.column(col_idx);
    let n = batch.num_rows();
    let mut out = Vec::with_capacity(n);
    match col.data_type() {
        DataType::Int8 => {
            let arr = col.as_primitive::<Int8Type>();
            for i in 0..n {
                out.push(if arr.is_null(i) { 0.0 } else { arr.value(i) as f32 });
            }
        }
        DataType::Int32 => {
            let arr = col.as_primitive::<Int32Type>();
            for i in 0..n {
                out.push(if arr.is_null(i) { 0.0 } else { arr.value(i) as f32 });
            }
        }
        DataType::Int64 => {
            let arr = col.as_primitive::<Int64Type>();
            for i in 0..n {
                out.push(if arr.is_null(i) { 0.0 } else { arr.value(i) as f32 });
            }
        }
        DataType::Float32 => {
            let arr = col.as_primitive::<Float32Type>();
            for i in 0..n {
                out.push(if arr.is_null(i) { 0.0 } else { arr.value(i) });
            }
        }
        DataType::Float64 => {
            let arr = col.as_primitive::<Float64Type>();
            for i in 0..n {
                out.push(if arr.is_null(i) { 0.0 } else { arr.value(i) as f32 });
            }
        }
        DataType::Utf8 => {
            let arr = col.as_string::<i32>();
            for i in 0..n {
                if arr.is_null(i) {
                    out.push(0.0);
                } else {
                    let s = arr.value(i);
                    out.push(if s.eq_ignore_ascii_case("buy") || s.eq_ignore_ascii_case("b") {
                        1.0
                    } else if s.eq_ignore_ascii_case("sell") || s.eq_ignore_ascii_case("s") {
                        -1.0
                    } else {
                        0.0
                    });
                }
            }
        }
        _ => return None,
    }
    Some(out)
}

fn extract_sym_idx_col_opt(batch: &RecordBatch, default_symbol_idx: u16) -> Option<Vec<u16>> {
    let schema = batch.schema();
    let col_idx = schema.index_of("symbol_idx").ok()?;
    let col = batch.column(col_idx);
    let n = batch.num_rows();
    let mut out = Vec::with_capacity(n);
    match col.data_type() {
        DataType::UInt16 => {
            let arr = col.as_primitive::<UInt16Type>();
            for i in 0..n {
                out.push(if arr.is_null(i) {
                    default_symbol_idx
                } else {
                    arr.value(i)
                });
            }
        }
        DataType::UInt32 => {
            let arr = col.as_primitive::<UInt32Type>();
            for i in 0..n {
                out.push(if arr.is_null(i) {
                    default_symbol_idx
                } else {
                    u16::try_from(arr.value(i)).unwrap_or(default_symbol_idx)
                });
            }
        }
        DataType::Int32 => {
            let arr = col.as_primitive::<Int32Type>();
            for i in 0..n {
                out.push(if arr.is_null(i) {
                    default_symbol_idx
                } else {
                    u16::try_from(arr.value(i)).unwrap_or(default_symbol_idx)
                });
            }
        }
        DataType::Int64 => {
            let arr = col.as_primitive::<Int64Type>();
            for i in 0..n {
                out.push(if arr.is_null(i) {
                    default_symbol_idx
                } else {
                    u16::try_from(arr.value(i)).unwrap_or(default_symbol_idx)
                });
            }
        }
        _ => return None,
    }
    Some(out)
}

/// Convert one Arrow `RecordBatch` into `TickRecord`s in-place (65,536-row streaming chunk).
pub fn decode_batch_into_ticks(
    batch: &RecordBatch,
    default_symbol_idx: u16,
    is_trade: bool,
    start_ns: Option<i64>,
    end_ns: Option<i64>,
    out: &mut Vec<TickRecord>,
) -> Result<(), String> {
    out.clear();
    let n = batch.num_rows();
    if n == 0 {
        return Ok(());
    }

    // Zero-copy fast path for standard non-null Quote Parquet (`ts_ns: Int64`, `bid: Float64`, `ask: Float64`)
    if !is_trade && start_ns.is_none() && end_ns.is_none() {
        let schema = batch.schema();
        if let (Ok(ts_i), Ok(bid_i), Ok(ask_i)) = (
            schema.index_of("ts_ns"),
            schema.index_of("bid"),
            schema.index_of("ask"),
        ) {
            if schema.index_of("symbol_idx").is_err()
                && schema.index_of("bid_size").is_err()
                && schema.index_of("bidSize").is_err()
                && schema.index_of("ask_size").is_err()
                && schema.index_of("askSize").is_err()
                && schema.index_of("volume").is_err()
            {
                let ts_col = batch.column(ts_i);
                let bid_col = batch.column(bid_i);
                let ask_col = batch.column(ask_i);
                if matches!(ts_col.data_type(), DataType::Int64)
                    && matches!(bid_col.data_type(), DataType::Float64)
                    && matches!(ask_col.data_type(), DataType::Float64)
                    && ts_col.null_count() == 0
                    && bid_col.null_count() == 0
                    && ask_col.null_count() == 0
                {
                    let ts_s = ts_col.as_primitive::<Int64Type>().values().as_ref();
                    let bid_s = bid_col.as_primitive::<Float64Type>().values().as_ref();
                    let ask_s = ask_col.as_primitive::<Float64Type>().values().as_ref();
                    out.reserve(n);
                    for i in 0..n {
                        let b = bid_s[i];
                        let a = ask_s[i];
                        if b > 0.0 && a > 0.0 && b.is_finite() && a.is_finite() {
                            out.push(TickRecord {
                                ts_ns: ts_s[i],
                                price_a: b,
                                price_b: a,
                                aux: 0.0,
                                aux_b: 0.0,
                                symbol_idx: default_symbol_idx,
                                kind: 0,
                                flags: 0,
                                _pad: 0,
                            });
                        }
                    }
                    return Ok(());
                }
            }
        }
    }

    let ts = extract_ts_ns_col(batch)?;
    let syms = extract_sym_idx_col_opt(batch, default_symbol_idx);

    if is_trade {
        let prices = extract_f64_col_opt(batch, &["price", "last", "close"])
            .ok_or_else(|| "Trade Parquet missing 'price' column".to_string())?;
        let sizes = extract_f64_col_opt(batch, &["size", "qty", "volume", "amount"]);
        let sides = extract_side_col_opt(batch);
        out.reserve(n);
        for i in 0..n {
            let t = ts[i];
            if let Some(s) = start_ns {
                if t < s {
                    continue;
                }
            }
            if let Some(e) = end_ns {
                if t >= e {
                    continue;
                }
            }
            let p = prices[i];
            if !p.is_finite() || p <= 0.0 {
                continue;
            }
            let sz = sizes.as_ref().map_or(0.0, |v| v[i]);
            let sd = sides.as_ref().map_or(0.0, |v| v[i]);
            let sym = syms.as_ref().map_or(default_symbol_idx, |v| v[i]);
            out.push(TickRecord {
                ts_ns: t,
                price_a: p,
                price_b: if sz.is_finite() { sz } else { 0.0 },
                aux: sd,
                aux_b: 0.0,
                symbol_idx: sym,
                kind: 1,
                flags: 0,
                _pad: 0,
            });
        }
    } else {
        let bids = extract_f64_col_opt(batch, &["bid", "bid_price", "bidPrice"])
            .ok_or_else(|| "Quote Parquet missing 'bid' column".to_string())?;
        let asks = extract_f64_col_opt(batch, &["ask", "ask_price", "askPrice"])
            .ok_or_else(|| "Quote Parquet missing 'ask' column".to_string())?;
        let bid_sizes = extract_f64_col_opt(batch, &["bid_size", "bidSize", "volume"]);
        let ask_sizes = extract_f64_col_opt(batch, &["ask_size", "askSize"]);
        out.reserve(n);
        for i in 0..n {
            let t = ts[i];
            if let Some(s) = start_ns {
                if t < s {
                    continue;
                }
            }
            if let Some(e) = end_ns {
                if t >= e {
                    continue;
                }
            }
            let b = bids[i];
            let a = asks[i];
            if !(b.is_finite() && a.is_finite() && b > 0.0 && a > 0.0) {
                continue;
            }
            let bsz = bid_sizes.as_ref().map_or(0.0, |v| v[i]);
            let asz = ask_sizes.as_ref().map_or(0.0, |v| v[i]);
            let sym = syms.as_ref().map_or(default_symbol_idx, |v| v[i]);
            out.push(TickRecord {
                ts_ns: t,
                price_a: b,
                price_b: a,
                aux: if bsz.is_finite() { bsz as f32 } else { 0.0 },
                aux_b: if asz.is_finite() { asz as f32 } else { 0.0 },
                symbol_idx: sym,
                kind: 0,
                flags: 0,
                _pad: 0,
            });
        }
    }
    Ok(())
}

/// Single-symbol sequential Parquet stream (zero-overhead fast path).
struct SingleSymbolParquetStream {
    files: Vec<(PathBuf, u16)>,
    file_idx: usize,
    is_trade: bool,
    start_ns: Option<i64>,
    end_ns: Option<i64>,
    reader: Option<parquet::arrow::arrow_reader::ParquetRecordBatchReader>,
    chunk: Vec<TickRecord>,
    chunk_pos: usize,
}

impl SingleSymbolParquetStream {
    fn new(
        files: Vec<(PathBuf, u16)>,
        is_trade: bool,
        start_ns: Option<i64>,
        end_ns: Option<i64>,
    ) -> Self {
        Self {
            files,
            file_idx: 0,
            is_trade,
            start_ns,
            end_ns,
            reader: None,
            chunk: Vec::with_capacity(PARQUET_BATCH_SIZE),
            chunk_pos: 0,
        }
    }

    fn open_next_file(&mut self) -> Result<bool, String> {
        while self.file_idx < self.files.len() {
            let (ref path, _) = self.files[self.file_idx];
            let file = File::open(path)
                .map_err(|e| format!("Failed to open tick Parquet '{}': {e}", path.display()))?;
            let builder = ParquetRecordBatchReaderBuilder::try_new(file)
                .map_err(|e| format!("Failed to parse Parquet '{}': {e}", path.display()))?
                .with_batch_size(PARQUET_BATCH_SIZE);
            let rdr = builder
                .build()
                .map_err(|e| format!("Failed to build Parquet reader '{}': {e}", path.display()))?;
            self.reader = Some(rdr);
            return Ok(true);
        }
        Ok(false)
    }

    fn next_chunk(&mut self) -> Result<&[TickRecord], String> {
        loop {
            if self.reader.is_none() && !self.open_next_file()? {
                self.chunk.clear();
                self.chunk_pos = 0;
                return Ok(&[]);
            }
            let sym_idx = self.files[self.file_idx].1;
            let next_batch = match self.reader.as_mut() {
                Some(reader) => reader.next(),
                None => continue,
            };
            match next_batch {
                Some(Ok(batch)) => {
                    decode_batch_into_ticks(
                        &batch,
                        sym_idx,
                        self.is_trade,
                        self.start_ns,
                        self.end_ns,
                        &mut self.chunk,
                    )?;
                    self.chunk_pos = 0;
                    if !self.chunk.is_empty() {
                        return Ok(&self.chunk);
                    }
                }
                Some(Err(e)) => return Err(format!("Parquet read error: {e}")),
                None => {
                    self.reader = None;
                    self.file_idx += 1;
                }
            }
        }
    }

    fn next_tick(&mut self) -> Result<Option<TickRecord>, String> {
        if self.chunk_pos < self.chunk.len() {
            let rec = self.chunk[self.chunk_pos];
            self.chunk_pos += 1;
            return Ok(Some(rec));
        }
        let slice = self.next_chunk()?;
        if slice.is_empty() {
            return Ok(None);
        }
        let rec = slice[0];
        self.chunk_pos = 1;
        Ok(Some(rec))
    }
}

/// Min-heap item for k-way chronological tick merging across multiple symbols.
#[derive(Clone, Copy)]
struct HeapTickItem {
    rec: TickRecord,
    stream_idx: usize,
}

impl PartialEq for HeapTickItem {
    fn eq(&self, other: &Self) -> bool {
        self.rec.ts_ns == other.rec.ts_ns
            && self.rec.symbol_idx == other.rec.symbol_idx
            && self.stream_idx == other.stream_idx
    }
}

impl Eq for HeapTickItem {}

impl PartialOrd for HeapTickItem {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

impl Ord for HeapTickItem {
    fn cmp(&self, other: &Self) -> Ordering {
        // Reversed for Rust BinaryHeap (max-heap -> min-heap by ts_ns, then symbol_idx, then stream_idx)
        (other.rec.ts_ns, other.rec.symbol_idx, other.stream_idx).cmp(&(
            self.rec.ts_ns,
            self.rec.symbol_idx,
            self.stream_idx,
        ))
    }
}

enum ParquetStreamInner {
    Single(SingleSymbolParquetStream),
    Multi {
        streams: Vec<SingleSymbolParquetStream>,
        heap: BinaryHeap<HeapTickItem>,
        initialized: bool,
        merged_chunk: Vec<TickRecord>,
        chunk_pos: usize,
    },
}

/// Streaming 65,536-row Parquet reader across one or more Parquet files (peak RAM ~25–40 MiB on 30M+ ticks).
///
/// Automatically uses a zero-overhead sequential fast path for single-symbol streams and a deterministic
/// k-way min-heap chronological merge whenever multiple symbols are present.
pub struct ParquetTickStream {
    inner: ParquetStreamInner,
}

impl ParquetTickStream {
    pub fn new(
        files: Vec<(PathBuf, u16)>,
        is_trade: bool,
        start_ns: Option<i64>,
        end_ns: Option<i64>,
    ) -> Self {
        let mut distinct_syms: Vec<u16> = Vec::new();
        for &(_, sym) in &files {
            if !distinct_syms.contains(&sym) {
                distinct_syms.push(sym);
            }
        }
        if distinct_syms.len() <= 1 {
            return Self {
                inner: ParquetStreamInner::Single(SingleSymbolParquetStream::new(
                    files, is_trade, start_ns, end_ns,
                )),
            };
        }
        distinct_syms.sort_unstable();
        let mut streams = Vec::with_capacity(distinct_syms.len());
        for sym in distinct_syms {
            let sym_files: Vec<(PathBuf, u16)> =
                files.iter().filter(|(_, s)| *s == sym).cloned().collect();
            streams.push(SingleSymbolParquetStream::new(
                sym_files, is_trade, start_ns, end_ns,
            ));
        }
        Self {
            inner: ParquetStreamInner::Multi {
                streams,
                heap: BinaryHeap::new(),
                initialized: false,
                merged_chunk: Vec::with_capacity(PARQUET_BATCH_SIZE),
                chunk_pos: 0,
            },
        }
    }

    /// Fill the internal 65,536-row chunk buffer and return a slice of ticks (empty on EOF).
    pub fn next_chunk(&mut self) -> Result<&[TickRecord], String> {
        match &mut self.inner {
            ParquetStreamInner::Single(s) => s.next_chunk(),
            ParquetStreamInner::Multi {
                streams,
                heap,
                initialized,
                merged_chunk,
                chunk_pos,
            } => {
                if !*initialized {
                    *initialized = true;
                    for (idx, st) in streams.iter_mut().enumerate() {
                        if let Some(rec) = st.next_tick()? {
                            heap.push(HeapTickItem { rec, stream_idx: idx });
                        }
                    }
                }
                merged_chunk.clear();
                *chunk_pos = 0;
                while merged_chunk.len() < PARQUET_BATCH_SIZE {
                    let Some(item) = heap.pop() else {
                        break;
                    };
                    merged_chunk.push(item.rec);
                    if let Some(next_rec) = streams[item.stream_idx].next_tick()? {
                        heap.push(HeapTickItem {
                            rec: next_rec,
                            stream_idx: item.stream_idx,
                        });
                    }
                }
                Ok(merged_chunk.as_slice())
            }
        }
    }

    /// Fill the internal 65,536-row chunk buffer and return the number of loaded records (0 on EOF).
    pub fn load_next_chunk(&mut self) -> Result<usize, String> {
        Ok(self.next_chunk()?.len())
    }

    /// Borrow the most recently loaded chunk without mutating stream state.
    #[inline]
    pub fn current_chunk(&self) -> &[TickRecord] {
        match &self.inner {
            ParquetStreamInner::Single(s) => &s.chunk,
            ParquetStreamInner::Multi { merged_chunk, .. } => merged_chunk.as_slice(),
        }
    }

    /// Pull a single tick in strict chronological order across all symbols.
    pub fn next_tick(&mut self) -> Result<Option<TickRecord>, String> {
        match &mut self.inner {
            ParquetStreamInner::Single(s) => s.next_tick(),
            ParquetStreamInner::Multi {
                merged_chunk,
                chunk_pos,
                ..
            } => {
                if *chunk_pos < merged_chunk.len() {
                    let rec = merged_chunk[*chunk_pos];
                    *chunk_pos += 1;
                    return Ok(Some(rec));
                }
                let slice = self.next_chunk()?;
                if slice.is_empty() {
                    return Ok(None);
                }
                let rec = slice[0];
                if let ParquetStreamInner::Multi { chunk_pos, .. } = &mut self.inner {
                    *chunk_pos = 1;
                }
                Ok(Some(rec))
            }
        }
    }
}

// ── 40-Byte Aligned Read-Only Mmap Builder & Reader ───────────────────────────

/// Stream-decode one or more Parquet files into a 40-byte aligned `mmap` binary file.
pub fn build_tick_mmap_from_parquet(
    files: &[(PathBuf, u16)],
    output_path: &Path,
    is_trade: bool,
    n_symbols: u32,
    start_ns: Option<i64>,
    end_ns: Option<i64>,
) -> Result<MmapHeader64, String> {
    if let Some(parent) = output_path.parent() {
        std::fs::create_dir_all(parent)
            .map_err(|e| format!("Failed to create mmap dir '{}': {e}", parent.display()))?;
    }
    let file = OpenOptions::new()
        .create(true)
        .truncate(true)
        .write(true)
        .open(output_path)
        .map_err(|e| format!("Failed to create mmap file '{}': {e}", output_path.display()))?;
    let mut writer = BufWriter::with_capacity(4 * 1024 * 1024, file);

    // Reserve 64-byte header
    let placeholder = [0u8; 64];
    writer
        .write_all(&placeholder)
        .map_err(|e| format!("Failed writing mmap header: {e}"))?;

    let mut stream = ParquetTickStream::new(files.to_vec(), is_trade, start_ns, end_ns);
    let mut total_count: u64 = 0;
    let mut min_ts = i64::MAX;
    let mut max_ts = i64::MIN;

    loop {
        let chunk = stream.next_chunk()?;
        if chunk.is_empty() {
            break;
        }
        for rec in chunk {
            if rec.ts_ns < min_ts {
                min_ts = rec.ts_ns;
            }
            if rec.ts_ns > max_ts {
                max_ts = rec.ts_ns;
            }
        }
        total_count += chunk.len() as u64;
        // SAFETY: TickRecord is #[repr(C, align(8))] POD with exact 40-byte size (explicitly zeroed _pad).
        let bytes = unsafe {
            std::slice::from_raw_parts(
                chunk.as_ptr() as *const u8,
                chunk.len() * std::mem::size_of::<TickRecord>(),
            )
        };
        writer
            .write_all(bytes)
            .map_err(|e| format!("Failed writing mmap ticks: {e}"))?;
    }
    writer.flush().map_err(|e| format!("Failed flushing mmap: {e}"))?;
    let mut file = writer
        .into_inner()
        .map_err(|e| format!("Failed closing mmap writer: {e}"))?;

    let header = MmapHeader64 {
        magic: MMAP_MAGIC,
        version: MMAP_VERSION,
        record_kind: if is_trade { 1 } else { 0 },
        record_count: total_count,
        min_ts_ns: if total_count > 0 { min_ts } else { 0 },
        max_ts_ns: if total_count > 0 { max_ts } else { 0 },
        n_symbols,
        record_size: std::mem::size_of::<TickRecord>() as u32,
        _pad: [0; 4],
    };
    use std::io::{Seek, SeekFrom};
    file.seek(SeekFrom::Start(0))
        .map_err(|e| format!("Failed seeking mmap header: {e}"))?;
    // SAFETY: MmapHeader64 is #[repr(C, align(64))] POD with exact 64-byte size.
    let hdr_bytes = unsafe {
        std::slice::from_raw_parts(
            (&header as *const MmapHeader64) as *const u8,
            std::mem::size_of::<MmapHeader64>(),
        )
    };
    file.write_all(hdr_bytes)
        .map_err(|e| format!("Failed finalizing mmap header: {e}"))?;
    file.sync_data()
        .map_err(|e| format!("Failed syncing mmap file: {e}"))?;
    Ok(header)
}

/// Write raw slices into a 40-byte aligned `mmap` binary file directly (useful for tests & in-memory prep).
pub fn build_tick_mmap_from_records(
    records: &[TickRecord],
    output_path: &Path,
    record_kind: u32,
    n_symbols: u32,
) -> Result<MmapHeader64, String> {
    if let Some(parent) = output_path.parent() {
        std::fs::create_dir_all(parent)
            .map_err(|e| format!("Failed to create mmap dir '{}': {e}", parent.display()))?;
    }
    let file = OpenOptions::new()
        .create(true)
        .truncate(true)
        .write(true)
        .open(output_path)
        .map_err(|e| format!("Failed to create mmap file '{}': {e}", output_path.display()))?;
    let mut writer = BufWriter::with_capacity(4 * 1024 * 1024, file);
    let min_ts = records.iter().map(|r| r.ts_ns).min().unwrap_or(0);
    let max_ts = records.iter().map(|r| r.ts_ns).max().unwrap_or(0);
    let header = MmapHeader64 {
        magic: MMAP_MAGIC,
        version: MMAP_VERSION,
        record_kind,
        record_count: records.len() as u64,
        min_ts_ns: min_ts,
        max_ts_ns: max_ts,
        n_symbols,
        record_size: std::mem::size_of::<TickRecord>() as u32,
        _pad: [0; 4],
    };
    let hdr_bytes = unsafe {
        std::slice::from_raw_parts(
            (&header as *const MmapHeader64) as *const u8,
            std::mem::size_of::<MmapHeader64>(),
        )
    };
    writer
        .write_all(hdr_bytes)
        .map_err(|e| format!("Failed writing mmap header: {e}"))?;
    let body_bytes = unsafe {
        std::slice::from_raw_parts(
            records.as_ptr() as *const u8,
            records.len() * std::mem::size_of::<TickRecord>(),
        )
    };
    writer
        .write_all(body_bytes)
        .map_err(|e| format!("Failed writing mmap records: {e}"))?;
    writer.flush().map_err(|e| format!("Failed flushing mmap: {e}"))?;
    Ok(header)
}

/// Read-only memory-mapped tick file (explicitly dropped on scope exit so Windows unlocks the file).
pub struct MmapTickReader {
    mmap: Mmap,
    pub header: MmapHeader64,
}

impl MmapTickReader {
    pub fn open(path: &Path) -> Result<Self, String> {
        let file = File::open(path)
            .map_err(|e| format!("Failed to open mmap tick file '{}': {e}", path.display()))?;
        // SAFETY: Read-only mapping of immutable tick mmap file created before workers read it.
        let mmap = unsafe {
            Mmap::map(&file)
                .map_err(|e| format!("Failed to map tick file '{}': {e}", path.display()))?
        };
        if mmap.len() < 64 {
            return Err("Invalid mmap tick file: smaller than 64-byte header".to_string());
        }
        // SAFETY: Check alignment (OS page mappings are 4096-byte aligned >= 64).
        let base_ptr = mmap.as_ptr();
        if (base_ptr as usize) % 64 != 0 {
            return Err("Mmap base address is not 64-byte aligned".to_string());
        }
        let header = unsafe { *(base_ptr as *const MmapHeader64) };
        if header.magic != MMAP_MAGIC
            || header.version != MMAP_VERSION
            || header.record_size != std::mem::size_of::<TickRecord>() as u32
        {
            return Err("Invalid mmap tick file magic, version, or record_size".to_string());
        }
        let expected_bytes = 64usize
            .checked_add(
                (header.record_count as usize)
                    .checked_mul(std::mem::size_of::<TickRecord>())
                    .ok_or_else(|| "Mmap record_count overflow".to_string())?,
            )
            .ok_or_else(|| "Mmap size overflow".to_string())?;
        if mmap.len() < expected_bytes {
            return Err(format!(
                "Truncated mmap tick file: expected {} bytes, got {}",
                expected_bytes,
                mmap.len()
            ));
        }
        Ok(Self { mmap, header })
    }

    #[inline]
    pub fn records(&self) -> &[TickRecord] {
        let count = self.header.record_count as usize;
        if count == 0 {
            return &[];
        }
        // SAFETY: Offset 64 from 4096-byte page-aligned mmap is strictly 8-byte aligned,
        // and length was bounds-checked in `open`.
        unsafe {
            let ptr = self.mmap.as_ptr().add(64) as *const TickRecord;
            std::slice::from_raw_parts(ptr, count)
        }
    }
}

// ── Multi-Stream Time-Ordered Event Merge (K-Way Heap) ────────────────────────

struct HeapEntry {
    ts_ns: i64,
    priority: u16,
    sub_priority: u8,
    stream_id: usize,
    seq: u64,
    event: MarketEvent,
}

impl PartialEq for HeapEntry {
    fn eq(&self, other: &Self) -> bool {
        self.ts_ns == other.ts_ns
            && self.priority == other.priority
            && self.sub_priority == other.sub_priority
            && self.stream_id == other.stream_id
            && self.seq == other.seq
    }
}

impl Eq for HeapEntry {}

impl PartialOrd for HeapEntry {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

impl Ord for HeapEntry {
    fn cmp(&self, other: &Self) -> Ordering {
        // Reverse order for BinaryHeap min-heap behavior
        other
            .ts_ns
            .cmp(&self.ts_ns)
            .then_with(|| other.priority.cmp(&self.priority))
            .then_with(|| other.sub_priority.cmp(&self.sub_priority))
            .then_with(|| other.stream_id.cmp(&self.stream_id))
            .then_with(|| other.seq.cmp(&self.seq))
    }
}

/// Deterministic priority queue merging heterogeneous event streams in strict `(ts_ns, priority)` order.
pub struct EventClock {
    heap: BinaryHeap<HeapEntry>,
    seq: u64,
}

impl EventClock {
    pub fn new() -> Self {
        Self {
            heap: BinaryHeap::new(),
            seq: 0,
        }
    }

    pub fn push(&mut self, stream_id: usize, event: MarketEvent) {
        let ts_ns = event.ts_ns();
        let priority = event.priority();
        let sub_priority = event.sub_priority();
        let seq = self.seq;
        self.seq = self.seq.wrapping_add(1);
        self.heap.push(HeapEntry {
            ts_ns,
            priority,
            sub_priority,
            stream_id,
            seq,
            event,
        });
    }

    #[inline]
    pub fn peek_ts(&self) -> Option<i64> {
        self.heap.peek().map(|e| e.ts_ns)
    }

    #[inline]
    pub fn peek_ts_priority(&self) -> Option<(i64, u16)> {
        self.heap.peek().map(|e| (e.ts_ns, e.priority))
    }

    #[inline]
    pub fn pop(&mut self) -> Option<(usize, MarketEvent)> {
        self.heap.pop().map(|e| (e.stream_id, e.event))
    }

    #[inline]
    pub fn is_empty(&self) -> bool {
        self.heap.is_empty()
    }
}

impl Default for EventClock {
    fn default() -> Self {
        Self::new()
    }
}
