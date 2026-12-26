//! PyO3 wrappers for reusable streaming primitives (`BarAggregator`, `RollingHistoryBuffer`,
//! `StreamingIndicatorEngine`).
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList};

use crate::streaming::{
    AggregatedBar, BarAggregator, HistorySample, QuotePriceBasis, RollingHistoryBuffer,
    StreamingIndicatorEngine,
};

#[pyclass(name = "BarAggregator")]
pub struct PyBarAggregator {
    inner: BarAggregator,
}

#[pymethods]
impl PyBarAggregator {
    #[new]
    #[pyo3(signature = (n_symbols, interval_ns, basis="mid"))]
    fn new(n_symbols: usize, interval_ns: i64, basis: &str) -> PyResult<Self> {
        if interval_ns <= 0 {
            return Err(PyValueError::new_err("interval_ns must be positive"));
        }
        let b = match basis.trim().to_ascii_lowercase().as_str() {
            "bid" => QuotePriceBasis::Bid,
            "ask" => QuotePriceBasis::Ask,
            _ => QuotePriceBasis::Mid,
        };
        Ok(Self {
            inner: BarAggregator::new(n_symbols, interval_ns, b),
        })
    }

    fn on_quote<'py>(
        &mut self,
        py: Python<'py>,
        symbol_idx: usize,
        ts_ns: i64,
        bid: f64,
        ask: f64,
        size: f64,
    ) -> PyResult<Option<Bound<'py, PyDict>>> {
        let Some(bar) = self.inner.on_quote(symbol_idx, ts_ns, bid, ask, size) else {
            return Ok(None);
        };
        Ok(Some(agg_bar_to_dict(py, &bar)?))
    }

    fn on_trade<'py>(
        &mut self,
        py: Python<'py>,
        symbol_idx: usize,
        ts_ns: i64,
        price: f64,
        size: f64,
        side: i8,
    ) -> PyResult<Option<Bound<'py, PyDict>>> {
        let Some(bar) = self.inner.on_trade(symbol_idx, ts_ns, price, size, side) else {
            return Ok(None);
        };
        Ok(Some(agg_bar_to_dict(py, &bar)?))
    }

    fn flush_closed<'py>(&mut self, py: Python<'py>, now_ns: i64) -> PyResult<Bound<'py, PyList>> {
        let out = PyList::empty(py);
        for b in self.inner.flush_closed(now_ns) {
            out.append(agg_bar_to_dict(py, &b)?)?;
        }
        Ok(out)
    }

    fn flush_all<'py>(&mut self, py: Python<'py>) -> PyResult<Bound<'py, PyList>> {
        let out = PyList::empty(py);
        for b in self.inner.flush_all() {
            out.append(agg_bar_to_dict(py, &b)?)?;
        }
        Ok(out)
    }
}

fn agg_bar_to_dict<'py>(py: Python<'py>, b: &AggregatedBar) -> PyResult<Bound<'py, PyDict>> {
    let d = PyDict::new(py);
    d.set_item("symbol_idx", b.symbol_idx)?;
    d.set_item("open_time_ns", b.open_time_ns)?;
    d.set_item("close_time_ns", b.close_time_ns)?;
    d.set_item("open", b.open)?;
    d.set_item("high", b.high)?;
    d.set_item("low", b.low)?;
    d.set_item("close", b.close)?;
    d.set_item("volume", b.volume)?;
    d.set_item("buy_volume", b.buy_volume)?;
    d.set_item("sell_volume", b.sell_volume)?;
    d.set_item("spread", b.mean_spread)?;
    d.set_item("tick_count", b.tick_count)?;
    Ok(d)
}

#[pyclass(name = "RollingHistoryBuffer")]
pub struct PyRollingHistoryBuffer {
    inner: RollingHistoryBuffer,
}

#[pymethods]
impl PyRollingHistoryBuffer {
    #[new]
    fn new(n_symbols: usize, capacity: usize) -> Self {
        Self {
            inner: RollingHistoryBuffer::new(n_symbols, capacity),
        }
    }

    #[pyo3(signature = (symbol_idx, ts_ns, open, high, low, close, volume=0.0, turnover=0.0, bid=0.0, ask=0.0))]
    #[allow(clippy::too_many_arguments)]
    fn push(
        &mut self,
        symbol_idx: usize,
        ts_ns: i64,
        open: f64,
        high: f64,
        low: f64,
        close: f64,
        volume: f64,
        turnover: f64,
        bid: f64,
        ask: f64,
    ) {
        self.inner.push(
            symbol_idx,
            HistorySample {
                ts_ns,
                open,
                high,
                low,
                close,
                volume,
                turnover,
                bid,
                ask,
            },
        );
    }

    fn len(&self, symbol_idx: usize) -> usize {
        self.inner.len(symbol_idx)
    }
    fn closes(&self, symbol_idx: usize, n: usize) -> Vec<f64> {
        self.inner.closes(symbol_idx, n)
    }
    fn opens(&self, symbol_idx: usize, n: usize) -> Vec<f64> {
        self.inner.opens(symbol_idx, n)
    }
    fn highs(&self, symbol_idx: usize, n: usize) -> Vec<f64> {
        self.inner.highs(symbol_idx, n)
    }
    fn lows(&self, symbol_idx: usize, n: usize) -> Vec<f64> {
        self.inner.lows(symbol_idx, n)
    }
    fn volumes(&self, symbol_idx: usize, n: usize) -> Vec<f64> {
        self.inner.volumes(symbol_idx, n)
    }
    fn bids(&self, symbol_idx: usize, n: usize) -> Vec<f64> {
        self.inner.bids(symbol_idx, n)
    }
    fn asks(&self, symbol_idx: usize, n: usize) -> Vec<f64> {
        self.inner.asks(symbol_idx, n)
    }
}

#[pyclass(name = "StreamingIndicatorEngine")]
pub struct PyStreamingIndicatorEngine {
    inner: StreamingIndicatorEngine,
}

#[pymethods]
impl PyStreamingIndicatorEngine {
    #[new]
    fn new(n_symbols: usize) -> Self {
        Self {
            inner: StreamingIndicatorEngine::new(n_symbols),
        }
    }

    #[pyo3(signature = (name, kind, window=20, fast=12, slow=26, signal=9, num_std=2.0, field="close"))]
    #[allow(clippy::too_many_arguments)]
    fn register(
        &mut self,
        name: String,
        kind: &str,
        window: usize,
        fast: usize,
        slow: usize,
        signal: usize,
        num_std: f64,
        field: &str,
    ) -> PyResult<()> {
        self.inner
            .register_with_field(name, kind, window, fast, slow, signal, num_std, field)
            .map_err(PyValueError::new_err)
    }

    #[pyo3(signature = (symbol_idx, open, high, low, close, volume, turnover=f64::NAN))]
    #[allow(clippy::too_many_arguments)]
    fn update_ohlcv(
        &mut self,
        symbol_idx: usize,
        open: f64,
        high: f64,
        low: f64,
        close: f64,
        volume: f64,
        turnover: f64,
    ) {
        self.inner
            .update_ohlcv(symbol_idx, open, high, low, close, volume, turnover);
    }

    fn update_bar(&mut self, symbol_idx: usize, high: f64, low: f64, close: f64, volume: f64) {
        self.inner.update_bar(symbol_idx, high, low, close, volume);
    }

    fn update_price(&mut self, symbol_idx: usize, price: f64, volume: f64) {
        self.inner.update_price(symbol_idx, price, volume);
    }

    fn value(&self, name: &str, symbol_idx: usize) -> f64 {
        self.inner.value(name, symbol_idx)
    }

    fn names(&self) -> Vec<String> {
        self.inner.names()
    }
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<PyBarAggregator>()?;
    m.add_class::<PyRollingHistoryBuffer>()?;
    m.add_class::<PyStreamingIndicatorEngine>()?;
    Ok(())
}
