//! TALYX Quant Rust Strategy Execution Engine (`_talyx_quant_engine`).
//!
//! Crate root exposing core simulation modules and registering the PyO3 Python extension module.
pub mod bar_data;
pub mod driver;
pub mod engine;
pub mod event_clock;
pub mod ledger;
pub mod matcher;
pub mod parquet_sink;
pub mod py_api;
pub mod py_bridge;
pub mod rules;
pub mod streaming;
pub mod types;
pub mod venue;

pub use py_api::{
    PyBarAggregator, PyCancelToken, PyRollingHistoryBuffer, PySimulationSession,
    PyStreamingIndicatorEngine,
};

use pyo3::prelude::*;

#[pymodule]
fn _talyx_quant_engine(m: &Bound<'_, PyModule>) -> PyResult<()> {
    py_api::register_module(m)
}
