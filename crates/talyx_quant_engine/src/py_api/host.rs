//! PyO3 `StrategyHost` adapter with GIL release on pure-Rust scan intervals.
use std::sync::atomic::{AtomicBool, Ordering};

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyDict;

use crate::driver::StrategyHost;
use crate::engine::CallbackDispatch;
use crate::py_bridge::{fill_to_py_dict, order_to_py_dict, PyTickView, PyTradeTickView};
use crate::streaming::AggregatedBar;
use crate::types::TickRecord;

pub(super) struct PyStrategyHost<'py, 'a> {
    py: Python<'py>,
    dispatcher: &'a Bound<'py, PyAny>,
    has_pending_cmds: &'a AtomicBool,
    ctx_obj: Option<Bound<'py, PyAny>>,
    on_bar_step_fn: Option<Bound<'py, PyAny>>,
    on_tick_cb: Option<Bound<'py, PyAny>>,
    on_trade_cb: Option<Bound<'py, PyAny>>,
    on_timer_fn: Option<Bound<'py, PyAny>>,
    sync_handles_fn: Option<Bound<'py, PyAny>>,
    py_tick: Option<Py<PyTickView>>,
    py_trade: Option<Py<PyTradeTickView>>,
}

impl<'py, 'a> PyStrategyHost<'py, 'a> {
    pub(super) fn minimal(
        py: Python<'py>,
        dispatcher: &'a Bound<'py, PyAny>,
        has_pending_cmds: &'a AtomicBool,
    ) -> Self {
        Self {
            py,
            dispatcher,
            has_pending_cmds,
            ctx_obj: None,
            on_bar_step_fn: None,
            on_tick_cb: None,
            on_trade_cb: None,
            on_timer_fn: None,
            sync_handles_fn: None,
            py_tick: None,
            py_trade: None,
        }
    }

    pub(super) fn for_bars(
        py: Python<'py>,
        dispatcher: &'a Bound<'py, PyAny>,
        has_pending_cmds: &'a AtomicBool,
        has_strat_bar_cb: bool,
        has_on_timer: bool,
    ) -> PyResult<Self> {
        let on_bar_step_fn = if has_strat_bar_cb {
            Some(dispatcher.getattr("on_bar_step")?)
        } else {
            None
        };
        let on_timer_fn = if has_on_timer {
            Some(dispatcher.getattr("on_timer")?)
        } else {
            None
        };
        Ok(Self {
            py,
            dispatcher,
            has_pending_cmds,
            ctx_obj: None,
            on_bar_step_fn,
            on_tick_cb: None,
            on_trade_cb: None,
            on_timer_fn,
            sync_handles_fn: None,
            py_tick: None,
            py_trade: None,
        })
    }

    pub(super) fn for_ticks(
        py: Python<'py>,
        dispatcher: &'a Bound<'py, PyAny>,
        has_pending_cmds: &'a AtomicBool,
        first_symbol: String,
        has_on_tick: bool,
        has_on_trade: bool,
        has_on_timer: bool,
    ) -> PyResult<Self> {
        let ctx_obj = Some(dispatcher.getattr("ctx")?);
        let on_tick_cb = if has_on_tick {
            Some(dispatcher.getattr("on_tick_direct")?)
        } else {
            None
        };
        let on_trade_cb = if has_on_trade {
            Some(dispatcher.getattr("on_trade_direct")?)
        } else {
            None
        };
        let on_timer_fn = if has_on_timer {
            Some(dispatcher.getattr("on_timer")?)
        } else {
            None
        };
        let sync_handles_fn = dispatcher.getattr("sync_order_handles").ok();
        let py_tick = Some(Py::new(
            py,
            PyTickView {
                ts_ns: 0,
                symbol_idx: 0,
                symbol: first_symbol.clone(),
                bid: 0.0,
                ask: 0.0,
                bid_size: 0.0,
                ask_size: 0.0,
            },
        )?);
        let py_trade = Some(Py::new(
            py,
            PyTradeTickView {
                ts_ns: 0,
                symbol_idx: 0,
                symbol: first_symbol,
                price: 0.0,
                size: 0.0,
                side: 0,
            },
        )?);
        Ok(Self {
            py,
            dispatcher,
            has_pending_cmds,
            ctx_obj,
            on_bar_step_fn: None,
            on_tick_cb,
            on_trade_cb,
            on_timer_fn,
            sync_handles_fn,
            py_tick,
            py_trade,
        })
    }
}

impl<'py, 'a> StrategyHost for PyStrategyHost<'py, 'a> {
    type Error = PyErr;

    fn engine_error(msg: String) -> PyErr {
        PyValueError::new_err(msg)
    }

    fn sync_order_handles(&mut self) -> PyResult<()> {
        if let Some(ref f) = self.sync_handles_fn {
            f.call0()?;
        }
        Ok(())
    }

    fn on_bar_step(&mut self, bar: usize) -> PyResult<()> {
        if let Some(ref f) = self.on_bar_step_fn {
            f.call1((bar,))?;
        }
        Ok(())
    }

    fn on_tick(&mut self, rec: &TickRecord, symbol: &str) -> PyResult<()> {
        if let (Some(ref cb), Some(ref ctx), Some(ref py_tick)) =
            (&self.on_tick_cb, &self.ctx_obj, &self.py_tick)
        {
            {
                let mut tv = py_tick.borrow_mut(self.py);
                tv.ts_ns = rec.ts_ns;
                tv.symbol_idx = rec.symbol_idx as usize;
                if tv.symbol != symbol {
                    tv.symbol.clear();
                    tv.symbol.push_str(symbol);
                }
                tv.bid = rec.price_a;
                tv.ask = rec.price_b;
                tv.bid_size = rec.aux as f64;
                tv.ask_size = rec.aux_b as f64;
            }
            cb.call1((ctx, py_tick))?;
        }
        Ok(())
    }

    fn on_trade(&mut self, rec: &TickRecord, symbol: &str) -> PyResult<()> {
        if let (Some(ref cb), Some(ref ctx), Some(ref py_trade)) =
            (&self.on_trade_cb, &self.ctx_obj, &self.py_trade)
        {
            {
                let mut tv = py_trade.borrow_mut(self.py);
                tv.ts_ns = rec.ts_ns;
                tv.symbol_idx = rec.symbol_idx as usize;
                if tv.symbol != symbol {
                    tv.symbol.clear();
                    tv.symbol.push_str(symbol);
                }
                tv.price = rec.price_a;
                tv.size = rec.price_b;
                tv.side = rec.aux as i8;
            }
            cb.call1((ctx, py_trade))?;
        }
        Ok(())
    }

    fn on_timer(&mut self, timer_id: u32, fire_ns: i64) -> PyResult<()> {
        if let Some(ref f) = self.on_timer_fn {
            f.call1((timer_id, fire_ns))?;
        } else {
            self.dispatcher
                .call_method1("on_timer", (timer_id, fire_ns))?;
        }
        Ok(())
    }

    fn on_aggregated_bar(
        &mut self,
        rank: u16,
        b: &AggregatedBar,
        symbol: &str,
    ) -> PyResult<()> {
        let bd = PyDict::new(self.py);
        bd.set_item("timeframe_rank", rank)?;
        bd.set_item("symbol_idx", b.symbol_idx)?;
        bd.set_item("symbol", symbol)?;
        bd.set_item("open_time_ns", b.open_time_ns)?;
        bd.set_item("close_time_ns", b.close_time_ns)?;
        bd.set_item("open", b.open)?;
        bd.set_item("high", b.high)?;
        bd.set_item("low", b.low)?;
        bd.set_item("close", b.close)?;
        bd.set_item("volume", b.volume)?;
        bd.set_item("buy_volume", b.buy_volume)?;
        bd.set_item("sell_volume", b.sell_volume)?;
        bd.set_item("tick_count", b.tick_count)?;
        bd.set_item("spread", b.mean_spread)?;
        self.dispatcher.call_method1("on_aggregated_bar", (rank, bd))?;
        Ok(())
    }

    fn on_callback(&mut self, cb: CallbackDispatch) -> PyResult<()> {
        match cb {
            CallbackDispatch::OnFill(fill) => {
                let d = fill_to_py_dict(self.py, &fill)?;
                self.dispatcher.call_method1("on_fill", (d,))?;
            }
            CallbackDispatch::OnOrderAccepted(ord) => {
                let d = order_to_py_dict(self.py, &ord)?;
                self.dispatcher.call_method1("on_order_accepted", (d,))?;
            }
            CallbackDispatch::OnOrderModified(ord) => {
                let d = order_to_py_dict(self.py, &ord)?;
                self.dispatcher.call_method1("on_order_modified", (d,))?;
            }
            CallbackDispatch::OnOrderCancelled(ord) => {
                let d = order_to_py_dict(self.py, &ord)?;
                self.dispatcher.call_method1("on_order_cancelled", (d,))?;
            }
            CallbackDispatch::OnOrderRejected(ord) => {
                let d = order_to_py_dict(self.py, &ord)?;
                self.dispatcher.call_method1("on_order_rejected", (d,))?;
            }
            CallbackDispatch::OnOrderStatus(ord) => {
                let d = order_to_py_dict(self.py, &ord)?;
                self.dispatcher.call_method1("on_order_status", (d,))?;
            }
            CallbackDispatch::OnCorporateAction {
                symbol,
                instrument_id,
                ex_date,
                split_ratio,
                cash_dividend,
                prev_close,
                ex_price,
                price_scale,
                source,
            } => {
                let d = PyDict::new(self.py);
                d.set_item("symbol", symbol)?;
                d.set_item("instrumentId", instrument_id)?;
                d.set_item("exDate", ex_date)?;
                d.set_item("splitRatio", split_ratio)?;
                d.set_item("cashDividend", cash_dividend)?;
                d.set_item("prevClose", prev_close)?;
                d.set_item("exPrice", ex_price)?;
                d.set_item("priceScale", price_scale)?;
                d.set_item("source", source)?;
                self.dispatcher.call_method1("on_corporate_action", (d,))?;
            }
            CallbackDispatch::Log {
                ts_ms,
                kind,
                instrument,
                text,
            } => {
                self.dispatcher
                    .call_method1("on_log", (ts_ms, kind, instrument, text))?;
            }
        }
        Ok(())
    }

    fn allow_unblocked<R: Send, F: FnOnce() -> R + Send>(&mut self, f: F) -> R {
        self.py.allow_threads(f)
    }

    fn take_has_pending_cmds(&self) -> bool {
        self.has_pending_cmds.swap(false, Ordering::AcqRel)
    }

    fn clear_pending_cmds(&self) {
        self.has_pending_cmds.store(false, Ordering::Release);
    }
}
