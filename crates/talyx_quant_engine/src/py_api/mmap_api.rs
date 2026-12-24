//! PyO3 constructors for `PyBarMatrix` and 32-byte aligned tick mmap workspaces
//! (plus optional `bench-helpers` synthetic Parquet generators).
use std::path::PathBuf;

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyDict;

use crate::event_clock::{build_tick_mmap_from_parquet, build_tick_mmap_from_records};
use crate::py_bridge::{extract_bar_matrix, PyBarMatrix};
use crate::types::TickRecord;

#[pyfunction]
fn build_bar_matrix(data: &Bound<'_, PyAny>) -> PyResult<PyBarMatrix> {
    Ok(PyBarMatrix {
        inner: extract_bar_matrix(data)?,
    })
}

#[pyfunction]
#[pyo3(signature = (files, output_path, is_trade=false, n_symbols=1, start_ns=None, end_ns=None))]
fn build_tick_mmap<'py>(
    py: Python<'py>,
    files: Vec<(String, u16)>,
    output_path: String,
    is_trade: bool,
    n_symbols: u32,
    start_ns: Option<i64>,
    end_ns: Option<i64>,
) -> PyResult<Bound<'py, PyDict>> {
    let pairs: Vec<(PathBuf, u16)> = files
        .into_iter()
        .map(|(p, s)| (PathBuf::from(p), s))
        .collect();
    let out_p = PathBuf::from(&output_path);
    let hdr = py
        .allow_threads(|| {
            build_tick_mmap_from_parquet(&pairs, &out_p, is_trade, n_symbols, start_ns, end_ns)
        })
        .map_err(PyValueError::new_err)?;
    let d = PyDict::new(py);
    d.set_item("path", output_path)?;
    d.set_item("recordCount", hdr.record_count)?;
    d.set_item("minTsNs", hdr.min_ts_ns)?;
    d.set_item("maxTsNs", hdr.max_ts_ns)?;
    d.set_item("recordKind", hdr.record_kind)?;
    d.set_item("nSymbols", hdr.n_symbols)?;
    Ok(d)
}

pub(crate) fn buffer_as_contiguous_slice<'a, T: pyo3::buffer::Element>(
    buf: &'a pyo3::buffer::PyBuffer<T>,
    expected_len: usize,
    name: &str,
) -> PyResult<&'a [T]> {
    if !buf.is_c_contiguous() {
        return Err(PyValueError::new_err(format!(
            "{name} array must be C-contiguous"
        )));
    }
    if buf.item_count() != expected_len {
        return Err(PyValueError::new_err(format!(
            "{name} length {} does not match expected length {expected_len}",
            buf.item_count()
        )));
    }
    if expected_len == 0 {
        return Ok(&[]);
    }
    let ptr = buf.buf_ptr() as *const T;
    if ptr.is_null() {
        return Err(PyValueError::new_err(format!(
            "{name} array has null buffer pointer"
        )));
    }
    // SAFETY: Checked C-contiguous, non-null, exact item_count == expected_len > 0, and
    // buffer lifetime is bound to `buf` while holding the GIL.
    Ok(unsafe { std::slice::from_raw_parts(ptr, expected_len) })
}

#[pyfunction]
#[pyo3(signature = (ts_ns, price_a, price_b, output_path, is_trade=false, symbol_idx=0, n_symbols=1, bid_size=None, ask_size=None))]
#[allow(clippy::too_many_arguments)]
fn build_tick_mmap_from_arrays<'py>(
    py: Python<'py>,
    ts_ns: &Bound<'_, PyAny>,
    price_a: &Bound<'_, PyAny>,
    price_b: &Bound<'_, PyAny>,
    output_path: String,
    is_trade: bool,
    symbol_idx: u16,
    n_symbols: u32,
    bid_size: Option<&Bound<'_, PyAny>>,
    ask_size: Option<&Bound<'_, PyAny>>,
) -> PyResult<Bound<'py, PyDict>> {
    let ts_buf = pyo3::buffer::PyBuffer::<i64>::get(ts_ns)?;
    let pa_buf = pyo3::buffer::PyBuffer::<f64>::get(price_a)?;
    let pb_buf = pyo3::buffer::PyBuffer::<f64>::get(price_b)?;
    let bs_buf = bid_size.map(pyo3::buffer::PyBuffer::<f64>::get).transpose()?;
    let as_buf = ask_size.map(pyo3::buffer::PyBuffer::<f64>::get).transpose()?;
    let n = ts_buf.item_count();
    let ts_s = buffer_as_contiguous_slice(&ts_buf, n, "ts_ns")?;
    let pa_s = buffer_as_contiguous_slice(&pa_buf, n, "price_a")?;
    let pb_s = buffer_as_contiguous_slice(&pb_buf, n, "price_b")?;
    let bs_s = bs_buf
        .as_ref()
        .map(|b| buffer_as_contiguous_slice(b, n, "bid_size"))
        .transpose()?;
    let as_s = as_buf
        .as_ref()
        .map(|b| buffer_as_contiguous_slice(b, n, "ask_size"))
        .transpose()?;
    let kind: u8 = if is_trade { 1 } else { 0 };
    let mut recs = Vec::with_capacity(n);
    for i in 0..n {
        let aux = bs_s.map_or(0.0, |v| if v[i].is_finite() { v[i] as f32 } else { 0.0 });
        let aux_b = as_s.map_or(0.0, |v| if v[i].is_finite() { v[i] as f32 } else { 0.0 });
        recs.push(TickRecord {
            ts_ns: ts_s[i],
            price_a: pa_s[i],
            price_b: pb_s[i],
            aux,
            aux_b,
            symbol_idx,
            kind,
            flags: 0,
            _pad: 0,
        });
    }
    let out_p = PathBuf::from(&output_path);
    let hdr = py
        .allow_threads(|| build_tick_mmap_from_records(&recs, &out_p, kind as u32, n_symbols))
        .map_err(PyValueError::new_err)?;
    let d = PyDict::new(py);
    d.set_item("path", output_path)?;
    d.set_item("recordCount", hdr.record_count)?;
    d.set_item("minTsNs", hdr.min_ts_ns)?;
    d.set_item("maxTsNs", hdr.max_ts_ns)?;
    d.set_item("recordKind", hdr.record_kind)?;
    d.set_item("nSymbols", hdr.n_symbols)?;
    Ok(d)
}

#[cfg(feature = "bench-helpers")]
#[pyfunction]
#[pyo3(signature = (output_path, n_ticks, start_ts_ns=1_735_689_600_000_000_000, step_ns=100_000_000, base_price=2000.0, spread=0.20))]
fn write_synthetic_quotes_parquet(
    py: Python<'_>,
    output_path: String,
    n_ticks: usize,
    start_ts_ns: i64,
    step_ns: i64,
    base_price: f64,
    spread: f64,
) -> PyResult<usize> {
    use std::fs::File;
    use std::sync::Arc;

    use arrow_array::{ArrayRef, Float64Array, Int64Array, RecordBatch};
    use arrow_schema::{DataType, Field, Schema};
    use parquet::arrow::ArrowWriter;
    use parquet::basic::{Compression, ZstdLevel};
    use parquet::file::properties::WriterProperties;

    py.allow_threads(move || -> Result<usize, String> {
        let p = PathBuf::from(&output_path);
        if let Some(par) = p.parent() {
            std::fs::create_dir_all(par).map_err(|e| e.to_string())?;
        }
        let schema = Arc::new(Schema::new(vec![
            Field::new("ts_ns", DataType::Int64, false),
            Field::new("bid", DataType::Float64, false),
            Field::new("ask", DataType::Float64, false),
        ]));
        let mut props_builder = WriterProperties::builder().set_max_row_group_size(65_536);
        if let Ok(level) = ZstdLevel::try_new(1) {
            props_builder = props_builder.set_compression(Compression::ZSTD(level));
        }
        let props = props_builder.build();
        let file = File::create(&p).map_err(|e| e.to_string())?;
        let mut writer =
            ArrowWriter::try_new(file, schema.clone(), Some(props)).map_err(|e| e.to_string())?;
        let mut written = 0usize;
        let mut price = base_price;
        let mut state: u64 = 0x9E37_79B9_7F4A_7C15;
        while written < n_ticks {
            let chunk = (n_ticks - written).min(65_536);
            let mut ts = Vec::with_capacity(chunk);
            let mut bids = Vec::with_capacity(chunk);
            let mut asks = Vec::with_capacity(chunk);
            for i in 0..chunk {
                let idx = (written + i) as i64;
                state ^= state >> 12;
                state ^= state << 25;
                state ^= state >> 27;
                let r = state.wrapping_mul(0x2545_F491_4F6C_DD1D);
                let delta = ((r & 0xFFFF) as f64 / 65535.0 - 0.5) * 0.04;
                price = (price + delta).max(100.0);
                ts.push(start_ts_ns + idx * step_ns);
                bids.push(price);
                asks.push(price + spread);
            }
            let cols: Vec<ArrayRef> = vec![
                Arc::new(Int64Array::from(ts)),
                Arc::new(Float64Array::from(bids)),
                Arc::new(Float64Array::from(asks)),
            ];
            let batch =
                RecordBatch::try_new(schema.clone(), cols).map_err(|e| e.to_string())?;
            writer.write(&batch).map_err(|e| e.to_string())?;
            written += chunk;
        }
        writer.close().map_err(|e| e.to_string())?;
        Ok(written)
    })
    .map_err(PyValueError::new_err)
}

#[cfg(feature = "bench-helpers")]
#[pyfunction]
fn write_synthetic_fills_parquet_bench(
    py: Python<'_>,
    tables_dir: String,
    n_fills: usize,
) -> PyResult<usize> {
    use crate::parquet_sink::StreamingParquetSink;
    use crate::types::{FillRs, OrderSide, PositionSide, TradeRecordRs};

    py.allow_threads(move || -> Result<usize, String> {
        let mut sink = StreamingParquetSink::create(PathBuf::from(&tables_dir))?;
        let base_ns: i64 = 1_735_689_600_000_000_000;
        for i in 0..n_fills {
            let side = if i % 2 == 0 {
                OrderSide::Buy
            } else {
                OrderSide::Sell
            };
            let px = 2000.0 + ((i % 100) as f64) * 0.05;
            sink.push_fill(FillRs {
                fill_id: (i + 1) as u64,
                order_id: (i + 1) as u64,
                position_id: (i / 2 + 1) as u64,
                symbol_idx: 0,
                symbol: "FX:XAUUSD".to_string(),
                instrument_id: "fx_xauusd".to_string(),
                side,
                position_side: PositionSide::Net,
                qty: 0.1,
                price: px,
                base_price: px,
                bar_idx: (i / 100) as i64,
                bar_open_time_ns: base_ns + (i as i64) * 1_000_000_000,
                fill_time_ns: base_ns + (i as i64) * 1_000_000_000,
                fee: 0.35,
                tax: 0.0,
                spread_cost: 0.02,
                impact_cost: 0.0,
                tag: "bench".to_string(),
                is_liquidation: false,
                fx_rate: 1.0,
            })?;
            if i % 2 == 1 {
                sink.push_trade(TradeRecordRs {
                    trade_id: (i / 2 + 1) as u64,
                    position_id: (i / 2 + 1) as u64,
                    symbol_idx: 0,
                    symbol: "FX:XAUUSD".to_string(),
                    instrument_id: "fx_xauusd".to_string(),
                    side: "Long".to_string(),
                    entry_bar: ((i - 1) / 100) as i64,
                    exit_bar: Some((i / 100) as i64),
                    entry_time_ns: base_ns + ((i - 1) as i64) * 1_000_000_000,
                    exit_time_ns: Some(base_ns + (i as i64) * 1_000_000_000),
                    entry_bar_open_ns: base_ns + ((i - 1) as i64) * 1_000_000_000,
                    exit_bar_open_ns: Some(base_ns + (i as i64) * 1_000_000_000),
                    entry_price: 2000.0,
                    exit_price: Some(px),
                    mark_price: None,
                    qty: 0.1,
                    pnl: (px - 2000.0) * 10.0 - 0.70,
                    ret: Some(((px - 2000.0) * 10.0 - 0.70) / 20_000.0),
                    fees: 0.70,
                    spread: 0.04,
                    impact: 0.0,
                    funding: 0.0,
                    borrow: 0.0,
                    dividends: 0.0,
                    cash_in_lieu: 0.0,
                    mae: -0.001,
                    mfe: 0.002,
                    bars: 1,
                    days: 0.001,
                    exit_by: "signal".to_string(),
                    swap: 0.0,
                    tax: 0.0,
                })?;
            }
        }
        sink.finish()?;
        Ok(n_fills)
    })
    .map_err(PyValueError::new_err)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(build_bar_matrix, m)?)?;
    m.add_function(wrap_pyfunction!(build_tick_mmap, m)?)?;
    m.add_function(wrap_pyfunction!(build_tick_mmap_from_arrays, m)?)?;
    #[cfg(feature = "bench-helpers")]
    {
        m.add_function(wrap_pyfunction!(write_synthetic_quotes_parquet, m)?)?;
        m.add_function(wrap_pyfunction!(write_synthetic_fills_parquet_bench, m)?)?;
    }
    Ok(())
}
