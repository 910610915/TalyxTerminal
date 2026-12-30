//! Thin PyO3 `RustSimulationSession` facade over `SimulationCore` and `driver`.
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList};

use crate::bar_data::BarMatrixData;
use crate::driver::{
    flush_callbacks, run_bar_range as driver_run_bar_range,
    run_tick_driver_windowed as driver_run_tick_driver_windowed, CoreCell, TickSource,
};
use crate::engine::{SimulationCore, StrategyHooks};
use crate::event_clock::{CancelFlag, MmapTickReader, ParquetTickStream};
use crate::ledger::QuoteVal;
use crate::py_api::host::PyStrategyHost;
use crate::py_api::mmap_api::buffer_as_contiguous_slice;
use crate::py_api::PyCancelToken;
use crate::py_bridge::{
    extract_config, extract_spec, extract_tick_aux_data, order_to_py_dict, position_to_py_dict,
    py_list_fills, py_list_ledger, py_list_orders, py_list_trades, py_list_warnings, PyBarMatrix,
};
use crate::streaming::QuotePriceBasis;
use crate::types::{
    EventMode, IntrabarMode, OrderRequest, OrderSide, OrderType, PortfolioSnapshot, PositionMode,
    PositionSide, TickRecord, TimeInForce, TriggerBasis,
};

#[pyclass(name = "RustSimulationSession")]
pub struct PySimulationSession {
    core: CoreCell,
    bar_data: Option<Arc<BarMatrixData>>,
    has_pending_cmds: AtomicBool,
}

#[pymethods]
impl PySimulationSession {
    /// Create a bar-mode (or hybrid bar+magnifier / bar+tick) session from a `PyBarMatrix`.
    #[staticmethod]
    #[pyo3(signature = (matrix, config, hooks, cancel_token=None, output_tables_dir=None))]
    fn from_bar_matrix(
        matrix: &PyBarMatrix,
        config: &Bound<'_, PyAny>,
        hooks: &Bound<'_, PyDict>,
        cancel_token: Option<&PyCancelToken>,
        output_tables_dir: Option<String>,
    ) -> PyResult<Self> {
        let mut cfg = extract_config(config)?;
        if cfg.event_mode == EventMode::Bars && cfg.intrabar_mode == IntrabarMode::Ohlc {
            cfg.latency_ns = 0;
        }
        let hk = parse_hooks(hooks)?;
        let data = matrix.inner.clone();
        let has_ca = data.corporate_actions.iter().any(|v| !v.is_empty());
        let has_funding = data.funding_events.iter().any(|v| !v.is_empty());
        let first_funding = data
            .funding_events
            .iter()
            .filter_map(|v| v.first().map(|e| e.time_ns))
            .min()
            .unwrap_or(1i64 << 62);
        let cflag = cancel_token
            .map(|c| c.flag.clone())
            .unwrap_or_else(CancelFlag::new);

        let mut core = SimulationCore::new(
            data.specs.clone(),
            cfg,
            data.fx_rates.is_some(),
            has_ca,
            has_funding,
            data.mark_open.is_some(),
            first_funding,
            hk,
            cflag,
        )
        .map_err(PyValueError::new_err)?;
        if let Some(dir) = output_tables_dir {
            core.enable_parquet_sink(PathBuf::from(dir))
                .map_err(PyValueError::new_err)?;
        }
        Ok(Self {
            core: CoreCell::new(core),
            bar_data: Some(data),
            has_pending_cmds: AtomicBool::new(false),
        })
    }

    /// Create a pure tick-mode (`quotes` or `trades`) session from `InstrumentSpec` list
    /// with optional auxiliary accounting tables (`fx_events`, `funding_events`,
    /// `corporate_actions`, `session_boundaries`, `mark_events`, `index_events`) for full
    /// multi-asset lifecycle parity.
    #[staticmethod]
    #[pyo3(signature = (
        specs,
        config,
        hooks,
        cancel_token=None,
        output_tables_dir=None,
        fx_events=None,
        funding_events=None,
        corporate_actions=None,
        session_boundaries=None,
        mark_events=None,
        index_events=None
    ))]
    #[allow(clippy::too_many_arguments)]
    fn from_specs(
        specs: &Bound<'_, PyAny>,
        config: &Bound<'_, PyAny>,
        hooks: &Bound<'_, PyDict>,
        cancel_token: Option<&PyCancelToken>,
        output_tables_dir: Option<String>,
        fx_events: Option<&Bound<'_, PyAny>>,
        funding_events: Option<&Bound<'_, PyAny>>,
        corporate_actions: Option<&Bound<'_, PyAny>>,
        session_boundaries: Option<&Bound<'_, PyAny>>,
        mark_events: Option<&Bound<'_, PyAny>>,
        index_events: Option<&Bound<'_, PyAny>>,
    ) -> PyResult<Self> {
        let mut sp_vec = Vec::new();
        for item in specs.try_iter()? {
            sp_vec.push(extract_spec(&item?)?);
        }
        let n_syms = sp_vec.len();
        let mut cfg = extract_config(config)?;
        if cfg.event_mode == EventMode::Bars && cfg.intrabar_mode == IntrabarMode::Ohlc {
            cfg.latency_ns = 0;
        }
        let hk = parse_hooks(hooks)?;
        let cflag = cancel_token
            .map(|c| c.flag.clone())
            .unwrap_or_else(CancelFlag::new);

        let has_any_aux = fx_events.is_some()
            || funding_events.is_some()
            || corporate_actions.is_some()
            || session_boundaries.is_some()
            || mark_events.is_some()
            || index_events.is_some();
        let aux_opt = if has_any_aux {
            Some(extract_tick_aux_data(
                n_syms,
                fx_events,
                funding_events,
                corporate_actions,
                session_boundaries,
                mark_events,
                index_events,
            )?)
        } else {
            None
        };

        let has_fx = aux_opt.as_ref().is_some_and(|a| a.has_fx());
        let has_ca = aux_opt.as_ref().is_some_and(|a| a.has_ca());
        let has_funding = aux_opt.as_ref().is_some_and(|a| a.has_funding());
        let has_mark = aux_opt.as_ref().is_some_and(|a| a.has_mark());
        let first_funding = aux_opt
            .as_ref()
            .map_or(1i64 << 62, |a| a.first_funding_ns());

        let mut core = SimulationCore::new(
            sp_vec,
            cfg,
            has_fx,
            has_ca,
            has_funding,
            has_mark,
            first_funding,
            hk,
            cflag,
        )
        .map_err(PyValueError::new_err)?;
        if let Some(aux) = aux_opt {
            core.set_tick_aux(aux);
        }
        if let Some(dir) = output_tables_dir {
            core.enable_parquet_sink(PathBuf::from(dir))
                .map_err(PyValueError::new_err)?;
        }
        Ok(Self {
            core: CoreCell::new(core),
            bar_data: None,
            has_pending_cmds: AtomicBool::new(false),
        })
    }

    // ── ExecutionRuntime Protocol Properties & Inspection ─────────────────────

    #[getter]
    fn now_ns(&self) -> i64 {
        self.core.borrow().event_ns
    }

    #[getter]
    fn bar_index(&self) -> i64 {
        self.core.borrow().current_bar
    }

    #[getter]
    fn visible_bar(&self) -> i64 {
        self.core.borrow().visible_bar
    }

    #[getter]
    fn cash(&self) -> f64 {
        self.core.borrow().ledger.cash
    }

    #[getter]
    fn equity(&self) -> f64 {
        self.core.borrow().current_equity()
    }

    #[getter]
    fn bankrupt(&self) -> bool {
        self.core.borrow().ledger.bankrupt
    }

    #[getter]
    fn bankruptcy_deficit(&self) -> f64 {
        self.core.borrow().ledger.bankruptcy_deficit
    }

    #[getter]
    fn currency(&self) -> String {
        self.core.borrow().ledger.currency.clone()
    }

    #[getter]
    fn position_mode(&self) -> String {
        self.core.borrow().ledger.position_mode.as_str().to_string()
    }

    #[getter]
    fn locked_short_proceeds(&self) -> f64 {
        self.core.borrow().ledger.total_locked_short_proceeds()
    }

    fn capital_model_for(&self, sym_idx: usize) -> String {
        self.core.borrow().ledger.capital_models[sym_idx]
            .as_str()
            .to_string()
    }

    fn set_warmup_mode(&self, enabled: bool) {
        self.core.borrow_mut().warmup_mode = enabled;
    }

    fn begin_warmup_isolation(&self) {
        self.core.borrow_mut().begin_warmup_isolation();
    }

    fn end_warmup_isolation(&self) {
        self.core.borrow_mut().end_warmup_isolation();
    }

    fn set_cursor(&self, current_bar: i64, visible_bar: i64, event_ns: i64) {
        let mut core = self.core.borrow_mut();
        core.current_bar = current_bar;
        core.visible_bar = visible_bar;
        core.event_ns = event_ns;
        if let Some(ref d) = self.bar_data {
            if current_bar >= 0 && (current_bar as usize) < d.n_bars {
                let b = current_bar as usize;
                for s in 0..d.n_syms {
                    let cl = d.raw_close_at(b, s);
                    core.event_quotes[s] = QuoteVal::from_single(cl);
                    core.live_last[s] = cl;
                }
            }
        }
    }

    fn update_hooks(&self, hooks: &Bound<'_, PyDict>) -> PyResult<()> {
        let hk = parse_hooks(hooks)?;
        self.core.borrow_mut().hooks = hk;
        Ok(())
    }

    fn next_oco_group(&self) -> u64 {
        self.core.borrow_mut().venue.next_oco_group()
    }

    fn event_price(&self, sym_idx: usize) -> f64 {
        self.core.borrow().event_price(sym_idx)
    }

    fn fx_rate_at(&self, bar_idx: i64, sym_idx: usize) -> f64 {
        self.core
            .borrow()
            .fx_rate_at(self.bar_data.as_deref(), bar_idx, sym_idx)
    }

    #[pyo3(signature = (sym_idx, mark=None, index=None))]
    fn set_reference_prices(&self, sym_idx: usize, mark: Option<f64>, index: Option<f64>) {
        self.core
            .borrow_mut()
            .set_reference_prices(sym_idx, mark, index);
    }

    fn position_qty(&self, sym_idx: usize, position_side: i32) -> f64 {
        self.core
            .borrow()
            .ledger
            .qty_for(sym_idx, PositionSide::from_i32(position_side))
    }

    fn sellable_qty(&self, sym_idx: usize) -> f64 {
        let core = self.core.borrow();
        core.ledger
            .positions
            .iter()
            .filter(|p| p.symbol_idx == sym_idx && p.qty > 0.0)
            .map(|p| p.sellable_qty)
            .sum()
    }

    fn positions<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyList>> {
        let core = self.core.borrow();
        let out = PyList::empty(py);
        for &idx in &core.ledger.active_indices {
            out.append(position_to_py_dict(py, &core.ledger.positions[idx])?)?;
        }
        Ok(out)
    }

    fn active_symbol_indices(&self) -> Vec<usize> {
        let core = self.core.borrow();
        let mut syms: Vec<usize> = core
            .ledger
            .active_indices
            .iter()
            .map(|&idx| core.ledger.positions[idx].symbol_idx)
            .collect();
        if core.ledger.position_mode != PositionMode::Net && syms.len() > 1 {
            syms.sort_unstable();
            syms.dedup();
        }
        syms
    }

    #[allow(clippy::type_complexity)]
    fn positions_tuples(
        &self,
    ) -> Vec<(
        (usize, u64, i32, f64, f64, f64, f64, f64),
        (i64, i64, i64, f64, f64, f64, f64, u64, u64),
        (String, f64, f64, f64, f64, f64, f64, f64, f64, f64, f64),
    )> {
        let core = self.core.borrow();
        let mut out = Vec::with_capacity(core.ledger.active_indices.len());
        for &idx in &core.ledger.active_indices {
            let p = &core.ledger.positions[idx];
            out.push((
                (
                    p.symbol_idx,
                    p.position_id,
                    p.position_side as i32,
                    p.qty,
                    p.avg_entry_price,
                    p.cost_basis,
                    p.sellable_qty,
                    p.locked_short_proceeds,
                ),
                (
                    p.entry_bar,
                    p.entry_bar_open_ns,
                    p.entry_time_ns,
                    p.peak_qty,
                    p.mae,
                    p.mfe,
                    p.last_valid_price,
                    p.sl_order_id,
                    p.tp_order_id,
                ),
                (
                    p.entry_tag.clone(),
                    p.trade_fees,
                    p.trade_tax,
                    p.trade_spread,
                    p.trade_impact,
                    p.trade_funding,
                    p.trade_swap,
                    p.trade_borrow,
                    p.trade_dividends,
                    p.trade_cash_in_lieu,
                    p.trade_realized_partial,
                ),
            ));
        }
        out
    }

    fn position<'py>(
        &self,
        py: Python<'py>,
        sym_idx: usize,
        position_side: i32,
        position_id: u64,
    ) -> PyResult<Option<Bound<'py, PyDict>>> {
        let core = self.core.borrow();
        let pside = PositionSide::from_i32(position_side);
        if let Some(idx) = core.ledger.find_position_index(sym_idx, pside, position_id) {
            return Ok(Some(position_to_py_dict(py, &core.ledger.positions[idx])?));
        }
        Ok(None)
    }

    #[pyo3(signature = (sym_idx=None))]
    fn open_orders<'py>(
        &self,
        py: Python<'py>,
        sym_idx: Option<usize>,
    ) -> PyResult<Bound<'py, PyList>> {
        let orders = self.core.borrow().venue.visible_open_orders(sym_idx);
        py_list_orders(py, &orders)
    }

    fn order_by_id<'py>(
        &self,
        py: Python<'py>,
        order_id: u64,
    ) -> PyResult<Option<Bound<'py, PyDict>>> {
        let core = self.core.borrow();
        match core.venue.find_order_by_id(order_id) {
            Some(o) => Ok(Some(order_to_py_dict(py, o)?)),
            None => Ok(None),
        }
    }

    fn orders_by_ids<'py>(
        &self,
        py: Python<'py>,
        order_ids: Vec<u64>,
    ) -> PyResult<Bound<'py, PyList>> {
        let core = self.core.borrow();
        let out = PyList::empty(py);
        for oid in order_ids {
            if let Some(o) = core.venue.find_order_by_id(oid) {
                out.append(order_to_py_dict(py, o)?)?;
            }
        }
        Ok(out)
    }

    #[pyo3(signature = (
        symbol_idx,
        side,
        order_type,
        qty,
        limit_price=0.0,
        trigger_price=0.0,
        trail_offset=0.0,
        trail_pct=0.0,
        post_only=false,
        tif=1,
        reduce_only=false,
        trigger_basis=0,
        position_side=0,
        position_id=0,
        tag="",
        oco_group=0,
        parent_id=0,
        stop_loss=0.0,
        take_profit=0.0,
        stop_limit_price=0.0,
        stop_trigger_basis=0,
        is_strategy_risk_order=false,
        fill_on_close=false,
        is_full_close=false
    ))]
    #[allow(clippy::too_many_arguments)]
    fn submit_order<'py>(
        &self,
        py: Python<'py>,
        symbol_idx: usize,
        side: i32,
        order_type: i32,
        qty: f64,
        limit_price: f64,
        trigger_price: f64,
        trail_offset: f64,
        trail_pct: f64,
        post_only: bool,
        tif: i32,
        reduce_only: bool,
        trigger_basis: i32,
        position_side: i32,
        position_id: u64,
        tag: &str,
        oco_group: u64,
        parent_id: u64,
        stop_loss: f64,
        take_profit: f64,
        stop_limit_price: f64,
        stop_trigger_basis: i32,
        is_strategy_risk_order: bool,
        fill_on_close: bool,
        is_full_close: bool,
    ) -> PyResult<Option<Bound<'py, PyDict>>> {
        let req = build_order_request(
            symbol_idx,
            side,
            order_type,
            qty,
            limit_price,
            trigger_price,
            trail_offset,
            trail_pct,
            post_only,
            tif,
            reduce_only,
            trigger_basis,
            position_side,
            position_id,
            tag,
            oco_group,
            parent_id,
            stop_loss,
            take_profit,
            stop_limit_price,
            stop_trigger_basis,
            is_strategy_risk_order,
            fill_on_close,
            is_full_close,
        )?;
        let (ord_opt, has_cb) = {
            let mut core = self.core.borrow_mut();
            let ord = core
                .submit_order_from_strategy(self.bar_data.as_deref(), req)
                .map_err(PyValueError::new_err)?;
            let cb = !core.pending_callbacks.is_empty();
            (ord, cb)
        };
        if ord_opt.is_some() || has_cb {
            self.has_pending_cmds.store(true, Ordering::Release);
        }
        match ord_opt {
            Some(o) => Ok(Some(order_to_py_dict(py, &o)?)),
            None => Ok(None),
        }
    }

    #[pyo3(signature = (
        symbol_idx,
        side,
        order_type,
        qty,
        limit_price=0.0,
        trigger_price=0.0,
        trail_offset=0.0,
        trail_pct=0.0,
        post_only=false,
        tif=1,
        reduce_only=false,
        trigger_basis=0,
        position_side=0,
        position_id=0,
        tag="",
        oco_group=0,
        parent_id=0,
        stop_loss=0.0,
        take_profit=0.0,
        stop_limit_price=0.0,
        stop_trigger_basis=0,
        is_strategy_risk_order=false,
        fill_on_close=false,
        is_full_close=false
    ))]
    #[allow(clippy::too_many_arguments)]
    fn submit_order_fast(
        &self,
        symbol_idx: usize,
        side: i32,
        order_type: i32,
        qty: f64,
        limit_price: f64,
        trigger_price: f64,
        trail_offset: f64,
        trail_pct: f64,
        post_only: bool,
        tif: i32,
        reduce_only: bool,
        trigger_basis: i32,
        position_side: i32,
        position_id: u64,
        tag: &str,
        oco_group: u64,
        parent_id: u64,
        stop_loss: f64,
        take_profit: f64,
        stop_limit_price: f64,
        stop_trigger_basis: i32,
        is_strategy_risk_order: bool,
        fill_on_close: bool,
        is_full_close: bool,
    ) -> PyResult<Option<(u64, i32, f64, String)>> {
        let req = build_order_request(
            symbol_idx,
            side,
            order_type,
            qty,
            limit_price,
            trigger_price,
            trail_offset,
            trail_pct,
            post_only,
            tif,
            reduce_only,
            trigger_basis,
            position_side,
            position_id,
            tag,
            oco_group,
            parent_id,
            stop_loss,
            take_profit,
            stop_limit_price,
            stop_trigger_basis,
            is_strategy_risk_order,
            fill_on_close,
            is_full_close,
        )?;
        let (ord_opt, has_cb) = {
            let mut core = self.core.borrow_mut();
            let ord = core
                .submit_order_from_strategy(self.bar_data.as_deref(), req)
                .map_err(PyValueError::new_err)?;
            let cb = !core.pending_callbacks.is_empty();
            (ord, cb)
        };
        if ord_opt.is_some() || has_cb {
            self.has_pending_cmds.store(true, Ordering::Release);
        }
        match ord_opt {
            Some(o) => Ok(Some((o.order_id, o.status as i32, o.qty, o.reason))),
            None => Ok(None),
        }
    }

    #[pyo3(signature = (order_id, qty=None, limit_price=None, trigger_price=None, stop_loss=None, take_profit=None, trail_offset=None, trail_pct=None))]
    #[allow(clippy::too_many_arguments)]
    fn modify_order(
        &self,
        order_id: u64,
        qty: Option<f64>,
        limit_price: Option<f64>,
        trigger_price: Option<f64>,
        stop_loss: Option<f64>,
        take_profit: Option<f64>,
        trail_offset: Option<f64>,
        trail_pct: Option<f64>,
    ) -> bool {
        let ok = self.core.borrow_mut().modify_order_from_strategy(
            order_id,
            qty,
            limit_price,
            trigger_price,
            stop_loss,
            take_profit,
            trail_offset,
            trail_pct,
        );
        if ok {
            self.has_pending_cmds.store(true, Ordering::Release);
        }
        ok
    }

    #[pyo3(signature = (symbol_idx=None, position_id=None, position_side=None, stop_loss=None, take_profit=None, trigger_basis=None))]
    #[allow(clippy::too_many_arguments)]
    fn modify_position(
        &self,
        symbol_idx: Option<usize>,
        position_id: Option<u64>,
        position_side: Option<i32>,
        stop_loss: Option<f64>,
        take_profit: Option<f64>,
        trigger_basis: Option<i32>,
    ) -> PyResult<bool> {
        let pside = position_side.map(PositionSide::from_i32);
        let tb = trigger_basis.map(TriggerBasis::from_i32);
        let (ok, has_cb) = {
            let mut core = self.core.borrow_mut();
            let changed = core
                .modify_position_from_strategy(
                    self.bar_data.as_deref(),
                    symbol_idx,
                    position_id,
                    pside,
                    stop_loss,
                    take_profit,
                    tb,
                )
                .map_err(PyValueError::new_err)?;
            let cb = !core.pending_callbacks.is_empty();
            (changed, cb)
        };
        if ok || has_cb {
            self.has_pending_cmds.store(true, Ordering::Release);
        }
        Ok(ok)
    }

    #[pyo3(signature = (order_id, reason="cancelled_by_strategy"))]
    fn cancel_order(&self, order_id: u64, reason: &str) -> bool {
        let ok = self
            .core
            .borrow_mut()
            .cancel_order_from_strategy(order_id, reason.to_string());
        if ok {
            self.has_pending_cmds.store(true, Ordering::Release);
        }
        ok
    }

    #[pyo3(signature = (sym_idx=None, reason="cancelled_by_strategy"))]
    fn cancel_all(&self, sym_idx: Option<usize>, reason: &str) -> usize {
        let cnt = self
            .core
            .borrow_mut()
            .cancel_all_from_strategy(sym_idx, reason.to_string());
        if cnt > 0 {
            self.has_pending_cmds.store(true, Ordering::Release);
        }
        cnt
    }

    fn schedule_timer(&self, timer_id: u32, interval_ns: i64, first_fire_ns: i64) {
        self.core
            .borrow_mut()
            .schedule_timer(timer_id, interval_ns, first_fire_ns);
    }

    fn clear_timers(&self) {
        self.core.borrow_mut().clear_timers();
    }

    #[pyo3(signature = (timeframe_rank, interval_ns, basis="mid"))]
    fn add_bar_aggregator(
        &self,
        timeframe_rank: u16,
        interval_ns: i64,
        basis: &str,
    ) -> PyResult<()> {
        if interval_ns <= 0 {
            return Err(PyValueError::new_err(
                "interval_ns must be strictly positive",
            ));
        }
        let b = match basis.trim().to_ascii_lowercase().as_str() {
            "bid" => QuotePriceBasis::Bid,
            "ask" => QuotePriceBasis::Ask,
            _ => QuotePriceBasis::Mid,
        };
        self.core
            .borrow_mut()
            .add_bar_aggregator(timeframe_rank, interval_ns, b);
        Ok(())
    }

    #[pyo3(signature = (name, kind, window=20, fast=12, slow=26, signal=9, num_std=2.0, field="close"))]
    #[allow(clippy::too_many_arguments)]
    fn register_stream_indicator(
        &self,
        name: String,
        kind: &str,
        window: usize,
        fast: usize,
        slow: usize,
        signal: usize,
        num_std: f64,
        field: &str,
    ) -> PyResult<()> {
        self.core
            .borrow_mut()
            .stream_indicators
            .register_with_field(name, kind, window, fast, slow, signal, num_std, field)
            .map_err(PyValueError::new_err)
    }

    fn stream_indicator_value(&self, name: &str, symbol_idx: usize) -> f64 {
        self.core.borrow().stream_indicators.value(name, symbol_idx)
    }

    fn history_closes(&self, symbol_idx: usize, n: usize) -> Vec<f64> {
        self.core.borrow().history_buf.closes(symbol_idx, n)
    }
    fn history_opens(&self, symbol_idx: usize, n: usize) -> Vec<f64> {
        self.core.borrow().history_buf.opens(symbol_idx, n)
    }
    fn history_highs(&self, symbol_idx: usize, n: usize) -> Vec<f64> {
        self.core.borrow().history_buf.highs(symbol_idx, n)
    }
    fn history_lows(&self, symbol_idx: usize, n: usize) -> Vec<f64> {
        self.core.borrow().history_buf.lows(symbol_idx, n)
    }
    fn history_volumes(&self, symbol_idx: usize, n: usize) -> Vec<f64> {
        self.core.borrow().history_buf.volumes(symbol_idx, n)
    }
    fn history_bids(&self, symbol_idx: usize, n: usize) -> Vec<f64> {
        self.core.borrow().history_buf.bids(symbol_idx, n)
    }
    fn history_asks(&self, symbol_idx: usize, n: usize) -> Vec<f64> {
        self.core.borrow().history_buf.asks(symbol_idx, n)
    }

    fn snapshot_json(&self) -> PyResult<String> {
        let snap = self.core.borrow().snapshot_state();
        serde_json::to_string(&snap).map_err(|e| PyValueError::new_err(e.to_string()))
    }

    fn restore_snapshot_json(&self, json_str: &str) -> PyResult<()> {
        let snap: PortfolioSnapshot =
            serde_json::from_str(json_str).map_err(|e| PyValueError::new_err(e.to_string()))?;
        self.core
            .borrow_mut()
            .restore_snapshot(snap)
            .map_err(PyValueError::new_err)
    }

    #[pyo3(signature = (dispatcher, reason="walk_forward_handoff", preserve_attached_protective=true))]
    fn handoff_cancel_orders(
        &self,
        py: Python<'_>,
        dispatcher: &Bound<'_, PyAny>,
        reason: &str,
        preserve_attached_protective: bool,
    ) -> PyResult<()> {
        self.core
            .borrow_mut()
            .handoff_cancel_orders(reason, preserve_attached_protective)
            .map_err(PyValueError::new_err)?;
        let mut host = PyStrategyHost::minimal(py, dispatcher, &self.has_pending_cmds);
        flush_callbacks(&self.core, &mut host, true)
    }

    fn advance_cursors_before(&self, te_s: usize) -> PyResult<()> {
        if let Some(ref data) = self.bar_data {
            self.core.borrow_mut().advance_cursors_before(data, te_s);
        }
        Ok(())
    }

    fn finish_on_start(
        &self,
        py: Python<'_>,
        dispatcher: &Bound<'_, PyAny>,
        bar_mode: bool,
    ) -> PyResult<()> {
        self.core
            .borrow_mut()
            .drain_strategy_commands(bar_mode)
            .map_err(PyValueError::new_err)?;
        let mut host = PyStrategyHost::minimal(py, dispatcher, &self.has_pending_cmds);
        flush_callbacks(&self.core, &mut host, bar_mode)
    }

    #[pyo3(signature = (
        dispatcher,
        start_bar,
        end_bar,
        capture_bar=-1,
        tick_mmap_path=None,
        tick_parquet_files=None,
        tick_is_trade=false
    ))]
    #[allow(clippy::too_many_arguments)]
    fn run_bar_range<'py>(
        &self,
        py: Python<'py>,
        dispatcher: &Bound<'py, PyAny>,
        start_bar: usize,
        end_bar: usize,
        capture_bar: i64,
        tick_mmap_path: Option<String>,
        tick_parquet_files: Option<Vec<(String, u16)>>,
        tick_is_trade: bool,
    ) -> PyResult<Bound<'py, PyDict>> {
        let data = self
            .bar_data
            .as_ref()
            .ok_or_else(|| PyValueError::new_err("Session has no bar matrix"))?
            .clone();
        let (has_on_timer, has_strat_bar_cb) = {
            let c = self.core.borrow();
            (c.hooks.on_timer, c.hooks.on_bars || c.hooks.on_bar)
        };
        let mut host = PyStrategyHost::for_bars(
            py,
            dispatcher,
            &self.has_pending_cmds,
            has_strat_bar_cb,
            has_on_timer,
        )?;
        let out = driver_run_bar_range(
            &self.core,
            &data,
            &mut host,
            start_bar,
            end_bar,
            capture_bar,
            tick_mmap_path,
            tick_parquet_files,
            tick_is_trade,
        )?;

        let d = PyDict::new(py);
        d.set_item("equity_slice", out.equity_slice)?;
        d.set_item("daily_times_ns", out.daily_times_ns)?;
        d.set_item("daily_close_times_ns", out.daily_close_times_ns)?;
        d.set_item("daily_known_times_ns", out.daily_known_times_ns)?;
        d.set_item("daily_session_ids", out.daily_session_ids)?;
        d.set_item("daily_equity_pts", out.daily_equity_pts)?;
        if !out.lightweight {
            d.set_item("gross_exposure", out.gross_exposure)?;
            d.set_item("net_exposure", out.net_exposure)?;
            d.set_item("margin_used", out.margin_used)?;
            d.set_item("maint_margin", out.maint_margin)?;
            d.set_item("cash_series", out.cash_series)?;
            d.set_item("holdings_daily", out.holdings_daily)?;
        }
        if let Some(snap) = out.order_snapshot {
            d.set_item("order_snapshot", py_list_orders(py, &snap)?)?;
        }
        Ok(d)
    }

    fn finalize_and_collect<'py>(
        &self,
        py: Python<'py>,
        last_bar: i64,
    ) -> PyResult<Bound<'py, PyDict>> {
        let end_ns = self.core.borrow().event_ns;
        self.core
            .borrow_mut()
            .finalize_run(self.bar_data.as_deref(), last_bar, end_ns)
            .map_err(PyValueError::new_err)?;
        self.collect_summary_dict(py)
    }

    #[pyo3(signature = (dispatcher, files, is_trade=false, start_ns=None, end_ns=None, record_history=false, subdaily_bucket_ns=300_000_000_000))]
    #[allow(clippy::too_many_arguments)]
    fn run_tick_parquet<'py>(
        &self,
        py: Python<'py>,
        dispatcher: &Bound<'py, PyAny>,
        files: Vec<(String, u16)>,
        is_trade: bool,
        start_ns: Option<i64>,
        end_ns: Option<i64>,
        record_history: bool,
        subdaily_bucket_ns: i64,
    ) -> PyResult<Bound<'py, PyDict>> {
        let pairs: Vec<(PathBuf, u16)> = files
            .into_iter()
            .map(|(p, s)| (PathBuf::from(p), s))
            .collect();
        let mut stream = ParquetTickStream::new(pairs, is_trade, start_ns, end_ns);
        self.run_tick_source_py(
            py,
            dispatcher,
            TickSource::Parquet(&mut stream),
            record_history,
            subdaily_bucket_ns,
            start_ns,
            end_ns,
        )
    }

    #[pyo3(signature = (dispatcher, mmap_path, record_history=false, subdaily_bucket_ns=300_000_000_000, start_ns=None, end_ns=None))]
    #[allow(clippy::too_many_arguments)]
    fn run_tick_mmap<'py>(
        &self,
        py: Python<'py>,
        dispatcher: &Bound<'py, PyAny>,
        mmap_path: String,
        record_history: bool,
        subdaily_bucket_ns: i64,
        start_ns: Option<i64>,
        end_ns: Option<i64>,
    ) -> PyResult<Bound<'py, PyDict>> {
        let reader =
            MmapTickReader::open(&PathBuf::from(&mmap_path)).map_err(PyValueError::new_err)?;
        let all_recs = reader.records();
        let lo = start_ns.map_or(0, |s| all_recs.partition_point(|r| r.ts_ns < s));
        let hi = end_ns.map_or(all_recs.len(), |e| all_recs.partition_point(|r| r.ts_ns < e));
        let slice = if lo <= hi { &all_recs[lo..hi] } else { &[] };
        let res = self.run_tick_source_py(
            py,
            dispatcher,
            TickSource::Slice(slice),
            record_history,
            subdaily_bucket_ns,
            start_ns,
            end_ns,
        );
        // Explicit munmap BEFORE return!
        drop(reader);
        res
    }

    #[pyo3(signature = (dispatcher, ts_ns, price_a, price_b, is_trade=false, symbol_idx=0, record_history=false, subdaily_bucket_ns=300_000_000_000, bid_size=None, ask_size=None))]
    #[allow(clippy::too_many_arguments)]
    fn run_tick_arrays<'py>(
        &self,
        py: Python<'py>,
        dispatcher: &Bound<'py, PyAny>,
        ts_ns: &Bound<'_, PyAny>,
        price_a: &Bound<'_, PyAny>,
        price_b: &Bound<'_, PyAny>,
        is_trade: bool,
        symbol_idx: u16,
        record_history: bool,
        subdaily_bucket_ns: i64,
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
        let recs = py.allow_threads(|| {
            let mut out = Vec::with_capacity(n);
            for i in 0..n {
                let aux = bs_s.map_or(0.0, |v| if v[i].is_finite() { v[i] as f32 } else { 0.0 });
                let aux_b = as_s.map_or(0.0, |v| if v[i].is_finite() { v[i] as f32 } else { 0.0 });
                out.push(TickRecord {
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
            out
        });
        self.run_tick_source_py(
            py,
            dispatcher,
            TickSource::Slice(&recs),
            record_history,
            subdaily_bucket_ns,
            None,
            None,
        )
    }
}

impl PySimulationSession {
    #[allow(clippy::too_many_arguments)]
    fn run_tick_source_py<'py>(
        &self,
        py: Python<'py>,
        dispatcher: &Bound<'py, PyAny>,
        source: TickSource<'_>,
        record_history: bool,
        subdaily_bucket_ns: i64,
        window_start_ns: Option<i64>,
        window_end_ns: Option<i64>,
    ) -> PyResult<Bound<'py, PyDict>> {
        let (first_sym, has_on_tick, has_on_trade, has_on_timer) = {
            let core = self.core.borrow();
            (
                core.ledger
                    .specs
                    .first()
                    .map(|s| s.symbol.clone())
                    .unwrap_or_default(),
                core.hooks.on_tick,
                core.hooks.on_trade,
                core.hooks.on_timer,
            )
        };
        let mut host = PyStrategyHost::for_ticks(
            py,
            dispatcher,
            &self.has_pending_cmds,
            first_sym,
            has_on_tick,
            has_on_trade,
            has_on_timer,
        )?;
        let res = driver_run_tick_driver_windowed(
            &self.core,
            source,
            &mut host,
            record_history,
            subdaily_bucket_ns,
            window_start_ns,
            window_end_ns,
        )?;

        let out = self.collect_summary_dict(py)?;
        out.set_item("final_equity", res.final_equity)?;
        out.set_item("daily_times_ns", res.daily_times_ns)?;
        out.set_item("daily_session_ids", res.daily_session_ids)?;
        out.set_item("daily_equity_pts", res.daily_equity_pts)?;
        if !res.lightweight {
            out.set_item("gross_exposure", res.gross_exposure)?;
            out.set_item("net_exposure", res.net_exposure)?;
            out.set_item("margin_used", res.margin_used)?;
            out.set_item("maint_margin", res.maint_margin)?;
            out.set_item("cash_series", res.cash_series)?;
            out.set_item("holdings_daily", res.holdings_daily)?;
        }
        out.set_item("subdaily_times_ns", res.subdaily_times_ns)?;
        out.set_item("subdaily_equity_pts", res.subdaily_equity_pts)?;
        out.set_item("subdaily_bucket_ns", res.subdaily_bucket_ns)?;
        out.set_item("cancelled", res.cancelled)?;
        Ok(out)
    }

    fn collect_summary_dict<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let core = self.core.borrow();
        let d = PyDict::new(py);
        d.set_item("initial_capital", core.ledger.initial_capital)?;
        d.set_item("final_equity", core.current_equity())?;
        d.set_item("cash", core.ledger.cash)?;
        d.set_item("currency", &core.ledger.currency)?;
        d.set_item("bankrupt", core.ledger.bankrupt)?;
        d.set_item("bankruptcy_deficit", core.ledger.bankruptcy_deficit)?;
        d.set_item("bankrupt_bar", core.ledger.bankrupt_bar)?;
        d.set_item("total_fees", core.ledger.total_fees)?;
        d.set_item("total_tax", core.ledger.total_tax)?;
        d.set_item("total_spread", core.ledger.total_spread)?;
        d.set_item("total_impact", core.ledger.total_impact)?;
        d.set_item("total_funding", core.ledger.total_funding)?;
        d.set_item("total_swap", core.ledger.total_swap)?;
        d.set_item("total_borrow", core.ledger.total_borrow)?;
        d.set_item("total_margin_interest", core.ledger.total_margin_interest)?;
        d.set_item("total_traded_notional", core.ledger.total_traded_notional)?;
        d.set_item("closed_pnls", core.ledger.closed_pnls.clone())?;
        d.set_item("open_positions_count", core.ledger.active_indices.len())?;
        d.set_item("intraday_max_dd", core.ledger.intraday_max_dd)?;
        d.set_item("intraday_peak_gross", core.ledger.intraday_peak_gross)?;
        d.set_item("intraday_peak_net_abs", core.ledger.intraday_peak_net_abs)?;
        d.set_item("intraday_peak_margin", core.ledger.intraday_peak_margin)?;
        d.set_item(
            "intraday_peak_maint_margin",
            core.ledger.intraday_peak_maint_margin,
        )?;
        d.set_item("stop_first", core.venue.assumptions.stop_first)?;
        d.set_item("joint_extremes", core.venue.assumptions.joint_extremes)?;
        d.set_item(
            "hedged_ohlc_ambiguity",
            core.venue.assumptions.hedged_ohlc_ambiguity,
        )?;
        d.set_item("ticks_processed", core.ticks_processed)?;
        d.set_item("callbacks_dispatched", core.callbacks_dispatched)?;
        d.set_item("streamed_tables_dir", core.streamed_tables_dir.as_deref())?;
        d.set_item("fills_total", core.fills_total)?;
        d.set_item("orders_total", core.orders_total)?;
        d.set_item("trades_total", core.trades_total)?;
        d.set_item("ledger_total", core.ledger_total)?;
        d.set_item("warnings", py_list_warnings(py, &core.warnings)?)?;
        if !core.config.lightweight {
            d.set_item("fills", py_list_fills(py, &core.fills)?)?;
            d.set_item("orders", py_list_orders(py, core.venue.all_orders_slice())?)?;
            d.set_item("trades", py_list_trades(py, &core.trades)?)?;
            d.set_item("ledger", py_list_ledger(py, &core.ledger_entries)?)?;
        }
        Ok(d)
    }
}

#[allow(clippy::too_many_arguments)]
fn build_order_request(
    symbol_idx: usize,
    side: i32,
    order_type: i32,
    qty: f64,
    limit_price: f64,
    trigger_price: f64,
    trail_offset: f64,
    trail_pct: f64,
    post_only: bool,
    tif: i32,
    reduce_only: bool,
    trigger_basis: i32,
    position_side: i32,
    position_id: u64,
    tag: &str,
    oco_group: u64,
    parent_id: u64,
    stop_loss: f64,
    take_profit: f64,
    stop_limit_price: f64,
    stop_trigger_basis: i32,
    is_strategy_risk_order: bool,
    fill_on_close: bool,
    is_full_close: bool,
) -> PyResult<OrderRequest> {
    let side_e = OrderSide::from_i32(side)
        .ok_or_else(|| PyValueError::new_err(format!("Invalid side: {side}")))?;
    let ot_e = OrderType::from_i32(order_type)
        .ok_or_else(|| PyValueError::new_err(format!("Invalid order_type: {order_type}")))?;
    let mut req = OrderRequest::new(symbol_idx, side_e, ot_e, qty);
    req.limit_price = limit_price;
    req.trigger_price = trigger_price;
    req.trail_offset = trail_offset;
    req.trail_pct = trail_pct;
    req.post_only = post_only;
    req.tif = TimeInForce::from_i32(tif);
    req.reduce_only = reduce_only;
    req.trigger_basis = TriggerBasis::from_i32(trigger_basis);
    req.position_side = PositionSide::from_i32(position_side);
    req.position_id = position_id;
    req.tag = tag.to_string();
    req.oco_group = oco_group;
    req.parent_id = parent_id;
    req.stop_loss = stop_loss;
    req.take_profit = take_profit;
    req.stop_limit_price = stop_limit_price;
    req.stop_trigger_basis = TriggerBasis::from_i32(stop_trigger_basis);
    req.is_strategy_risk_order = is_strategy_risk_order;
    req.fill_on_close = fill_on_close;
    req.is_full_close = is_full_close;
    Ok(req)
}

fn parse_hooks(d: &Bound<'_, PyDict>) -> PyResult<StrategyHooks> {
    let get = |k: &str| -> bool {
        d.get_item(k)
            .ok()
            .flatten()
            .and_then(|v| v.extract::<bool>().ok())
            .unwrap_or(false)
    };
    Ok(StrategyHooks {
        on_start: get("on_start"),
        on_bars: get("on_bars"),
        on_bar: get("on_bar"),
        on_tick: get("on_tick"),
        on_trade: get("on_trade"),
        on_timer: get("on_timer"),
        on_fill: get("on_fill"),
        on_order_accepted: get("on_order_accepted"),
        on_order_modified: get("on_order_modified"),
        on_order_cancelled: get("on_order_cancelled"),
        on_order_rejected: get("on_order_rejected"),
        on_order_status: get("on_order_status"),
        on_corporate_action: get("on_corporate_action"),
    })
}
