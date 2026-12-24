//! PyO3 Python binding layer (`_talyx_quant_engine`).
//!
//! Organized by responsibility:
//! - `streaming_api`: `BarAggregator`, `RollingHistoryBuffer`, `StreamingIndicatorEngine`
//! - `rules_api`: standalone single-source-of-truth market rules functions
//! - `mmap_api`: bar matrix & tick mmap builders (plus optional `bench-helpers` writers)
//! - `host`: `PyStrategyHost` adapter implementing `StrategyHost` with GIL release
//! - `session`: `RustSimulationSession` stateful runtime facade

pub mod host;
pub mod mmap_api;
pub mod rules_api;
pub mod session;
pub mod streaming_api;

use pyo3::prelude::*;

use crate::event_clock::CancelFlag;
use crate::py_bridge::{PyBarMatrix, PyTickView, PyTradeTickView};
use crate::types::ABI_VERSION;

pub use session::PySimulationSession;
pub use streaming_api::{PyBarAggregator, PyRollingHistoryBuffer, PyStreamingIndicatorEngine};

const ENGINE_SOURCE_HASH: &str = env!("TALYX_ENGINE_SOURCE_HASH");
const ENGINE_BUILD_ID: &str = env!("TALYX_ENGINE_BUILD_ID");

#[pyfunction]
pub fn engine_build_id() -> &'static str {
    ENGINE_BUILD_ID
}

#[pyfunction]
pub fn abi_version() -> u32 {
    ABI_VERSION
}

#[pyfunction]
pub fn source_hash() -> &'static str {
    ENGINE_SOURCE_HASH
}

/// Atomic cancellation token checked every 16,384 ticks (<= 100 ms response).
#[pyclass(name = "CancelToken")]
#[derive(Clone)]
pub struct PyCancelToken {
    pub flag: CancelFlag,
}

#[pymethods]
impl PyCancelToken {
    #[new]
    fn new() -> Self {
        Self {
            flag: CancelFlag::new(),
        }
    }

    fn cancel(&self) {
        self.flag.cancel();
    }

    fn reset(&self) {
        self.flag.reset();
    }

    fn is_cancelled(&self) -> bool {
        self.flag.is_cancelled()
    }
}

pub fn register_module(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(engine_build_id, m)?)?;
    m.add_function(wrap_pyfunction!(abi_version, m)?)?;
    m.add_function(wrap_pyfunction!(source_hash, m)?)?;
    rules_api::register(m)?;
    mmap_api::register(m)?;
    m.add_class::<PyCancelToken>()?;
    m.add_class::<PyTickView>()?;
    m.add_class::<PyTradeTickView>()?;
    m.add_class::<PyBarMatrix>()?;
    m.add_class::<PySimulationSession>()?;
    streaming_api::register(m)?;
    Ok(())
}
