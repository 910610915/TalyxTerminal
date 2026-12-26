//! Pure-Rust unified simulation driver (`StrategyHost` trait, `CoreCell`, `EventClock` integration,
//! Bar/Magnifier/Intrabar-Tick loop, and Full-Tick Quote/Trade loop with GIL-free scan windows).
use std::sync::{Mutex, MutexGuard};

use crate::engine::{CallbackDispatch, SimulationCore};
use crate::streaming::AggregatedBar;
use crate::types::TickRecord;

pub mod aux_scheduler;
pub mod bar_driver;
pub mod snapshots;
pub mod tick_driver;

pub use bar_driver::{run_bar_range, BarRangeOutput};
pub use tick_driver::{run_tick_driver, run_tick_driver_windowed, TickRunOutput, TickSource};

/// Thread-safe strict reentrancy cell: catches any reentrant borrow immediately while allowing
/// background GC drops and GIL-free pure-Rust scans across threads.
pub struct CoreCell(Mutex<SimulationCore>);

impl CoreCell {
    #[inline]
    pub fn new(core: SimulationCore) -> Self {
        Self(Mutex::new(core))
    }

    #[inline]
    pub fn borrow(&self) -> MutexGuard<'_, SimulationCore> {
        self.0
            .try_lock()
            .expect("Strict reentrancy violation: RustSimulationSession locked while borrowed")
    }

    #[inline]
    pub fn borrow_mut(&self) -> MutexGuard<'_, SimulationCore> {
        self.0
            .try_lock()
            .expect("Strict reentrancy violation: RustSimulationSession locked while borrowed")
    }
}

/// Narrow host callback boundary decoupling the pure-Rust driver from Python/PyO3.
pub trait StrategyHost {
    type Error;

    fn engine_error(msg: String) -> Self::Error;

    fn on_bar_step(&mut self, bar: usize) -> Result<(), Self::Error>;
    fn on_tick(&mut self, rec: &TickRecord, symbol: &str) -> Result<(), Self::Error>;
    fn on_trade(&mut self, rec: &TickRecord, symbol: &str) -> Result<(), Self::Error>;
    fn on_timer(&mut self, timer_id: u32, fire_ns: i64) -> Result<(), Self::Error>;
    fn on_aggregated_bar(
        &mut self,
        rank: u16,
        bar: &AggregatedBar,
        symbol: &str,
    ) -> Result<(), Self::Error>;
    fn on_callback(&mut self, cb: CallbackDispatch) -> Result<(), Self::Error>;

    /// Sync Python `Order` handle snapshots when venue order state has changed.
    fn sync_order_handles(&mut self) -> Result<(), Self::Error> {
        Ok(())
    }

    /// Execute pure-Rust scan work without holding host runtime locks (PyO3 uses `py.allow_threads`).
    fn allow_unblocked<R: Send, F: FnOnce() -> R + Send>(&mut self, f: F) -> R {
        f()
    }

    fn take_has_pending_cmds(&self) -> bool {
        true
    }

    fn clear_pending_cmds(&self) {}
}

/// Drain all queued `CallbackDispatch` events WITHOUT holding ANY `CoreCell` lock!
/// Enforces `max_reentry_depth` across cascading same-timestamp callback submits and resets
/// `reentry_depth` unconditionally on exit (including on host exception).
pub fn flush_callbacks<H: StrategyHost>(
    core_cell: &CoreCell,
    host: &mut H,
    bar_mode: bool,
) -> Result<(), H::Error> {
    let mut cascade_depth: u32 = 0;
    let res: Result<(), H::Error> = (|| {
        loop {
            let batch: Vec<CallbackDispatch> = {
                let mut core = core_cell.borrow_mut();
                if core.pending_callbacks.is_empty() {
                    break;
                }
                core.pending_callbacks.drain(..).collect()
            };

            cascade_depth = cascade_depth.saturating_add(1);
            core_cell.borrow_mut().reentry_depth = cascade_depth;

            for ev in batch {
                host.on_callback(ev)?;
                host.clear_pending_cmds();
                core_cell
                    .borrow_mut()
                    .drain_strategy_commands(bar_mode)
                    .map_err(H::engine_error)?;
            }
        }
        Ok(())
    })();
    core_cell.borrow_mut().reentry_depth = 0;
    res
}
