//! G6 Streaming Parquet Direct Writer for `fills.parquet`, `orders.parquet`, `trades.parquet`,
//! and `ledger.parquet` (65,536-row chunks, Zstd compression, zero intermediate Python dicts).
use std::fs::File;
use std::path::{Path, PathBuf};
use std::sync::Arc;

use arrow_array::{
    ArrayRef, Float64Array, Int64Array, RecordBatch, StringArray, UInt64Array,
};
use arrow_schema::{DataType, Field, Schema};
use parquet::arrow::ArrowWriter;
use parquet::basic::{Compression, ZstdLevel};
use parquet::file::properties::WriterProperties;

use crate::types::{
    FillRs, LedgerEntryRs, OrderRs, OrderSide, TradeRecordRs, PARQUET_BATCH_SIZE,
};

fn writer_props() -> WriterProperties {
    let mut builder = WriterProperties::builder().set_max_row_group_size(PARQUET_BATCH_SIZE);
    if let Ok(level) = ZstdLevel::try_new(1) {
        builder = builder.set_compression(Compression::ZSTD(level));
    }
    builder.build()
}

fn fills_schema() -> Arc<Schema> {
    Arc::new(Schema::new(vec![
        Field::new("fillId", DataType::UInt64, false),
        Field::new("orderId", DataType::UInt64, false),
        Field::new("positionId", DataType::UInt64, false),
        Field::new("instrument", DataType::Utf8, false),
        Field::new("instrumentId", DataType::Utf8, false),
        Field::new("barIdx", DataType::Int64, false),
        Field::new("barOpenTime", DataType::Int64, false),
        Field::new("time", DataType::Int64, false),
        Field::new("side", DataType::Utf8, false),
        Field::new("price", DataType::Float64, false),
        Field::new("quantity", DataType::Float64, false),
        Field::new("fee", DataType::Float64, false),
        Field::new("tax", DataType::Float64, false),
        Field::new("spread", DataType::Float64, false),
        Field::new("impact", DataType::Float64, false),
        Field::new("tag", DataType::Utf8, true),
        Field::new("fxRate", DataType::Float64, false),
    ]))
}

fn orders_schema() -> Arc<Schema> {
    Arc::new(Schema::new(vec![
        Field::new("id", DataType::UInt64, false),
        Field::new("positionId", DataType::UInt64, false),
        Field::new("time", DataType::Int64, false),
        Field::new("filledAt", DataType::Int64, true),
        Field::new("instrument", DataType::Utf8, false),
        Field::new("side", DataType::Utf8, false),
        Field::new("type", DataType::Utf8, false),
        Field::new("qty", DataType::Float64, false),
        Field::new("filled", DataType::Float64, false),
        Field::new("price", DataType::Float64, false),
        Field::new("trigger", DataType::Float64, true),
        Field::new("status", DataType::Utf8, false),
        Field::new("reason", DataType::Utf8, true),
        Field::new("tag", DataType::Utf8, true),
    ]))
}

fn trades_schema() -> Arc<Schema> {
    Arc::new(Schema::new(vec![
        Field::new("id", DataType::UInt64, false),
        Field::new("positionId", DataType::UInt64, false),
        Field::new("instrument", DataType::Utf8, false),
        Field::new("instrumentId", DataType::Utf8, false),
        Field::new("side", DataType::Utf8, false),
        Field::new("entry", DataType::Int64, false),
        Field::new("entryBarTime", DataType::Int64, false),
        Field::new("exitBarTime", DataType::Int64, true),
        Field::new("exit", DataType::Int64, true),
        Field::new("entryPrice", DataType::Float64, false),
        Field::new("exitPrice", DataType::Float64, true),
        Field::new("markPrice", DataType::Float64, true),
        Field::new("exitBy", DataType::Utf8, false),
        Field::new("qty", DataType::Float64, false),
        Field::new("pnl", DataType::Float64, false),
        Field::new("ret", DataType::Float64, true),
        Field::new("fees", DataType::Float64, false),
        Field::new("tax", DataType::Float64, false),
        Field::new("spread", DataType::Float64, false),
        Field::new("impact", DataType::Float64, false),
        Field::new("funding", DataType::Float64, false),
        Field::new("swap", DataType::Float64, false),
        Field::new("borrow", DataType::Float64, false),
        Field::new("dividends", DataType::Float64, false),
        Field::new("cashInLieu", DataType::Float64, false),
        Field::new("mae", DataType::Float64, false),
        Field::new("mfe", DataType::Float64, false),
        Field::new("bars", DataType::Int64, false),
        Field::new("days", DataType::Float64, false),
    ]))
}

fn ledger_schema() -> Arc<Schema> {
    Arc::new(Schema::new(vec![
        Field::new("time", DataType::Int64, false),
        Field::new("barIdx", DataType::Int64, false),
        Field::new("instrument", DataType::Utf8, false),
        Field::new("kind", DataType::Utf8, false),
        Field::new("amount", DataType::Float64, false),
        Field::new("currency", DataType::Utf8, false),
        Field::new("rate", DataType::Float64, false),
        Field::new("detail", DataType::Utf8, false),
    ]))
}

fn fills_batch(schema: &Arc<Schema>, rows: &[FillRs]) -> Result<RecordBatch, String> {
    let cols: Vec<ArrayRef> = vec![
        Arc::new(UInt64Array::from_iter_values(rows.iter().map(|r| r.fill_id))),
        Arc::new(UInt64Array::from_iter_values(rows.iter().map(|r| r.order_id))),
        Arc::new(UInt64Array::from_iter_values(rows.iter().map(|r| r.position_id))),
        Arc::new(StringArray::from_iter_values(rows.iter().map(|r| r.symbol.as_str()))),
        Arc::new(StringArray::from_iter_values(rows.iter().map(|r| r.instrument_id.as_str()))),
        Arc::new(Int64Array::from_iter_values(rows.iter().map(|r| r.bar_idx))),
        Arc::new(Int64Array::from_iter_values(rows.iter().map(|r| r.bar_open_time_ns / 1_000_000))),
        Arc::new(Int64Array::from_iter_values(rows.iter().map(|r| r.fill_time_ns / 1_000_000))),
        Arc::new(StringArray::from_iter_values(rows.iter().map(|r| {
            if r.side == OrderSide::Buy { "buy" } else { "sell" }
        }))),
        Arc::new(Float64Array::from_iter_values(rows.iter().map(|r| r.price))),
        Arc::new(Float64Array::from_iter_values(rows.iter().map(|r| r.qty))),
        Arc::new(Float64Array::from_iter_values(rows.iter().map(|r| r.fee))),
        Arc::new(Float64Array::from_iter_values(rows.iter().map(|r| r.tax))),
        Arc::new(Float64Array::from_iter_values(rows.iter().map(|r| r.spread_cost))),
        Arc::new(Float64Array::from_iter_values(rows.iter().map(|r| r.impact_cost))),
        Arc::new(StringArray::from_iter(rows.iter().map(|r| {
            if r.tag.is_empty() { None } else { Some(r.tag.as_str()) }
        }))),
        Arc::new(Float64Array::from_iter_values(rows.iter().map(|r| {
            if r.fx_rate.is_finite() && r.fx_rate > 0.0 {
                r.fx_rate
            } else {
                1.0
            }
        }))),
    ];
    RecordBatch::try_new(schema.clone(), cols).map_err(|e| format!("fills RecordBatch error: {e}"))
}

fn orders_batch(schema: &Arc<Schema>, rows: &[OrderRs]) -> Result<RecordBatch, String> {
    let cols: Vec<ArrayRef> = vec![
        Arc::new(UInt64Array::from_iter_values(rows.iter().map(|o| o.order_id))),
        Arc::new(UInt64Array::from_iter_values(rows.iter().map(|o| o.position_id))),
        Arc::new(Int64Array::from_iter_values(rows.iter().map(|o| o.created_time_ns / 1_000_000))),
        Arc::new(Int64Array::from_iter(rows.iter().map(|o| {
            if o.filled_time_ns != 0 { Some(o.filled_time_ns / 1_000_000) } else { None }
        }))),
        Arc::new(StringArray::from_iter_values(rows.iter().map(|o| o.symbol.as_str()))),
        Arc::new(StringArray::from_iter_values(rows.iter().map(|o| {
            if o.side == OrderSide::Buy { "Buy" } else { "Sell" }
        }))),
        Arc::new(StringArray::from_iter_values(rows.iter().map(|o| o.order_type.label()))),
        Arc::new(Float64Array::from_iter_values(rows.iter().map(|o| o.qty))),
        Arc::new(Float64Array::from_iter_values(rows.iter().map(|o| o.filled_qty))),
        Arc::new(Float64Array::from_iter_values(rows.iter().map(|o| {
            if o.avg_fill_price != 0.0 {
                o.avg_fill_price
            } else if o.limit_price != 0.0 {
                o.limit_price
            } else {
                o.trigger_price
            }
        }))),
        Arc::new(Float64Array::from_iter(rows.iter().map(|o| {
            if o.trigger_price != 0.0 { Some(o.trigger_price) } else { None }
        }))),
        Arc::new(StringArray::from_iter_values(rows.iter().map(|o| {
            if o.is_liquidation { "Liquidation stop" } else { o.status.label() }
        }))),
        Arc::new(StringArray::from_iter(rows.iter().map(|o| {
            if o.reason.is_empty() { None } else { Some(o.reason.as_str()) }
        }))),
        Arc::new(StringArray::from_iter(rows.iter().map(|o| {
            if o.tag.is_empty() { None } else { Some(o.tag.as_str()) }
        }))),
    ];
    RecordBatch::try_new(schema.clone(), cols).map_err(|e| format!("orders RecordBatch error: {e}"))
}

fn trades_batch(schema: &Arc<Schema>, rows: &[TradeRecordRs]) -> Result<RecordBatch, String> {
    let cols: Vec<ArrayRef> = vec![
        Arc::new(UInt64Array::from_iter_values(rows.iter().map(|r| r.trade_id))),
        Arc::new(UInt64Array::from_iter_values(rows.iter().map(|r| r.position_id))),
        Arc::new(StringArray::from_iter_values(rows.iter().map(|r| r.symbol.as_str()))),
        Arc::new(StringArray::from_iter_values(rows.iter().map(|r| r.instrument_id.as_str()))),
        Arc::new(StringArray::from_iter_values(rows.iter().map(|r| r.side.as_str()))),
        Arc::new(Int64Array::from_iter_values(rows.iter().map(|r| r.entry_time_ns / 1_000_000))),
        Arc::new(Int64Array::from_iter_values(rows.iter().map(|r| r.entry_bar_open_ns / 1_000_000))),
        Arc::new(Int64Array::from_iter(rows.iter().map(|r| r.exit_bar_open_ns.map(|v| v / 1_000_000)))),
        Arc::new(Int64Array::from_iter(rows.iter().map(|r| r.exit_time_ns.map(|v| v / 1_000_000)))),
        Arc::new(Float64Array::from_iter_values(rows.iter().map(|r| r.entry_price))),
        Arc::new(Float64Array::from_iter(rows.iter().map(|r| r.exit_price))),
        Arc::new(Float64Array::from_iter(rows.iter().map(|r| r.mark_price))),
        Arc::new(StringArray::from_iter_values(rows.iter().map(|r| r.exit_by.as_str()))),
        Arc::new(Float64Array::from_iter_values(rows.iter().map(|r| r.qty))),
        Arc::new(Float64Array::from_iter_values(rows.iter().map(|r| r.pnl))),
        Arc::new(Float64Array::from_iter(rows.iter().map(|r| r.ret))),
        Arc::new(Float64Array::from_iter_values(rows.iter().map(|r| r.fees))),
        Arc::new(Float64Array::from_iter_values(rows.iter().map(|r| r.tax))),
        Arc::new(Float64Array::from_iter_values(rows.iter().map(|r| r.spread))),
        Arc::new(Float64Array::from_iter_values(rows.iter().map(|r| r.impact))),
        Arc::new(Float64Array::from_iter_values(rows.iter().map(|r| r.funding))),
        Arc::new(Float64Array::from_iter_values(rows.iter().map(|r| r.swap))),
        Arc::new(Float64Array::from_iter_values(rows.iter().map(|r| r.borrow))),
        Arc::new(Float64Array::from_iter_values(rows.iter().map(|r| r.dividends))),
        Arc::new(Float64Array::from_iter_values(rows.iter().map(|r| r.cash_in_lieu))),
        Arc::new(Float64Array::from_iter_values(rows.iter().map(|r| r.mae))),
        Arc::new(Float64Array::from_iter_values(rows.iter().map(|r| r.mfe))),
        Arc::new(Int64Array::from_iter_values(rows.iter().map(|r| r.bars))),
        Arc::new(Float64Array::from_iter_values(rows.iter().map(|r| r.days))),
    ];
    RecordBatch::try_new(schema.clone(), cols).map_err(|e| format!("trades RecordBatch error: {e}"))
}

fn ledger_batch(schema: &Arc<Schema>, rows: &[LedgerEntryRs]) -> Result<RecordBatch, String> {
    let cols: Vec<ArrayRef> = vec![
        Arc::new(Int64Array::from_iter_values(rows.iter().map(|r| r.time_ns / 1_000_000))),
        Arc::new(Int64Array::from_iter_values(rows.iter().map(|r| r.bar_idx))),
        Arc::new(StringArray::from_iter_values(rows.iter().map(|r| r.symbol.as_str()))),
        Arc::new(StringArray::from_iter_values(rows.iter().map(|r| r.kind.as_str()))),
        Arc::new(Float64Array::from_iter_values(rows.iter().map(|r| r.amount))),
        Arc::new(StringArray::from_iter_values(rows.iter().map(|r| r.currency.as_str()))),
        Arc::new(Float64Array::from_iter_values(rows.iter().map(|r| r.rate))),
        Arc::new(StringArray::from_iter_values(rows.iter().map(|r| r.detail.as_str()))),
    ];
    RecordBatch::try_new(schema.clone(), cols).map_err(|e| format!("ledger RecordBatch error: {e}"))
}

fn write_chunks<T, F>(
    path: &Path,
    schema: Arc<Schema>,
    rows: &[T],
    make_batch: F,
) -> Result<(), String>
where
    F: Fn(&Arc<Schema>, &[T]) -> Result<RecordBatch, String>,
{
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent)
            .map_err(|e| format!("Failed creating dir '{}': {e}", parent.display()))?;
    }
    let file = File::create(path)
        .map_err(|e| format!("Failed creating '{}': {e}", path.display()))?;
    let mut writer = ArrowWriter::try_new(file, schema.clone(), Some(writer_props()))
        .map_err(|e| format!("ArrowWriter init error for '{}': {e}", path.display()))?;
    if rows.is_empty() {
        let empty = make_batch(&schema, &[])?;
        writer
            .write(&empty)
            .map_err(|e| format!("Parquet write empty error: {e}"))?;
    } else {
        for chunk in rows.chunks(PARQUET_BATCH_SIZE) {
            let batch = make_batch(&schema, chunk)?;
            writer
                .write(&batch)
                .map_err(|e| format!("Parquet write chunk error: {e}"))?;
        }
    }
    writer
        .close()
        .map_err(|e| format!("Parquet close error for '{}': {e}", path.display()))?;
    Ok(())
}

/// Write `fills.parquet`, `orders.parquet`, `trades.parquet`, `ledger.parquet` directly from Rust slices.
pub fn write_tables_parquet(
    tables_dir: &Path,
    fills: &[FillRs],
    orders: &[OrderRs],
    trades: &[TradeRecordRs],
    ledger: &[LedgerEntryRs],
) -> Result<(), String> {
    write_chunks(&tables_dir.join("fills.parquet"), fills_schema(), fills, fills_batch)?;
    write_chunks(&tables_dir.join("orders.parquet"), orders_schema(), orders, orders_batch)?;
    write_chunks(&tables_dir.join("trades.parquet"), trades_schema(), trades, trades_batch)?;
    write_chunks(&tables_dir.join("ledger.parquet"), ledger_schema(), ledger, ledger_batch)?;
    Ok(())
}

/// Incremental streaming sink that flushes every `PARQUET_BATCH_SIZE` rows during a huge tick backtest.
pub struct StreamingParquetSink {
    pub tables_dir: PathBuf,
    fills_writer: ArrowWriter<File>,
    fills_schema: Arc<Schema>,
    fills_buf: Vec<FillRs>,
    orders_writer: ArrowWriter<File>,
    orders_schema: Arc<Schema>,
    orders_buf: Vec<OrderRs>,
    trades_writer: ArrowWriter<File>,
    trades_schema: Arc<Schema>,
    trades_buf: Vec<TradeRecordRs>,
    ledger_writer: ArrowWriter<File>,
    ledger_schema: Arc<Schema>,
    ledger_buf: Vec<LedgerEntryRs>,
    pub fills_count: u64,
    pub orders_count: u64,
    pub trades_count: u64,
    pub ledger_count: u64,
}

impl StreamingParquetSink {
    pub fn create(tables_dir: PathBuf) -> Result<Self, String> {
        std::fs::create_dir_all(&tables_dir)
            .map_err(|e| format!("Failed creating tables dir '{}': {e}", tables_dir.display()))?;
        let fs = fills_schema();
        let os = orders_schema();
        let ts = trades_schema();
        let ls = ledger_schema();
        let mk = |name: &str, schema: &Arc<Schema>| -> Result<ArrowWriter<File>, String> {
            let p = tables_dir.join(name);
            let f = File::create(&p)
                .map_err(|e| format!("Failed creating '{}': {e}", p.display()))?;
            ArrowWriter::try_new(f, schema.clone(), Some(writer_props()))
                .map_err(|e| format!("Failed ArrowWriter '{}': {e}", p.display()))
        };
        Ok(Self {
            fills_writer: mk("fills.parquet", &fs)?,
            fills_schema: fs,
            fills_buf: Vec::with_capacity(PARQUET_BATCH_SIZE),
            orders_writer: mk("orders.parquet", &os)?,
            orders_schema: os,
            orders_buf: Vec::with_capacity(PARQUET_BATCH_SIZE),
            trades_writer: mk("trades.parquet", &ts)?,
            trades_schema: ts,
            trades_buf: Vec::with_capacity(PARQUET_BATCH_SIZE),
            ledger_writer: mk("ledger.parquet", &ls)?,
            ledger_schema: ls,
            ledger_buf: Vec::with_capacity(PARQUET_BATCH_SIZE),
            tables_dir,
            fills_count: 0,
            orders_count: 0,
            trades_count: 0,
            ledger_count: 0,
        })
    }

    pub fn push_fill(&mut self, fill: FillRs) -> Result<(), String> {
        self.fills_count += 1;
        self.fills_buf.push(fill);
        if self.fills_buf.len() >= PARQUET_BATCH_SIZE {
            let batch = fills_batch(&self.fills_schema, &self.fills_buf)?;
            self.fills_writer
                .write(&batch)
                .map_err(|e| format!("fills flush error: {e}"))?;
            self.fills_buf.clear();
        }
        Ok(())
    }

    pub fn push_order(&mut self, order: OrderRs) -> Result<(), String> {
        self.orders_count += 1;
        self.orders_buf.push(order);
        if self.orders_buf.len() >= PARQUET_BATCH_SIZE {
            let batch = orders_batch(&self.orders_schema, &self.orders_buf)?;
            self.orders_writer
                .write(&batch)
                .map_err(|e| format!("orders flush error: {e}"))?;
            self.orders_buf.clear();
        }
        Ok(())
    }

    pub fn push_trade(&mut self, trade: TradeRecordRs) -> Result<(), String> {
        self.trades_count += 1;
        self.trades_buf.push(trade);
        if self.trades_buf.len() >= PARQUET_BATCH_SIZE {
            let batch = trades_batch(&self.trades_schema, &self.trades_buf)?;
            self.trades_writer
                .write(&batch)
                .map_err(|e| format!("trades flush error: {e}"))?;
            self.trades_buf.clear();
        }
        Ok(())
    }

    pub fn push_ledger(&mut self, entry: LedgerEntryRs) -> Result<(), String> {
        self.ledger_count += 1;
        self.ledger_buf.push(entry);
        if self.ledger_buf.len() >= PARQUET_BATCH_SIZE {
            let batch = ledger_batch(&self.ledger_schema, &self.ledger_buf)?;
            self.ledger_writer
                .write(&batch)
                .map_err(|e| format!("ledger flush error: {e}"))?;
            self.ledger_buf.clear();
        }
        Ok(())
    }

    pub fn finish(mut self) -> Result<(), String> {
        if !self.fills_buf.is_empty() || self.fills_count == 0 {
            let b = fills_batch(&self.fills_schema, &self.fills_buf)?;
            self.fills_writer.write(&b).map_err(|e| e.to_string())?;
        }
        self.fills_writer.close().map_err(|e| e.to_string())?;

        if !self.orders_buf.is_empty() || self.orders_count == 0 {
            let b = orders_batch(&self.orders_schema, &self.orders_buf)?;
            self.orders_writer.write(&b).map_err(|e| e.to_string())?;
        }
        self.orders_writer.close().map_err(|e| e.to_string())?;

        if !self.trades_buf.is_empty() || self.trades_count == 0 {
            let b = trades_batch(&self.trades_schema, &self.trades_buf)?;
            self.trades_writer.write(&b).map_err(|e| e.to_string())?;
        }
        self.trades_writer.close().map_err(|e| e.to_string())?;

        if !self.ledger_buf.is_empty() || self.ledger_count == 0 {
            let b = ledger_batch(&self.ledger_schema, &self.ledger_buf)?;
            self.ledger_writer.write(&b).map_err(|e| e.to_string())?;
        }
        self.ledger_writer.close().map_err(|e| e.to_string())?;
        Ok(())
    }
}
