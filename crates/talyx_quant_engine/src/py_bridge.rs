//! PyO3 conversion helpers, zero-copy `PyBuffer` matrix loader, and reusable Python view objects.
use std::collections::HashMap;
use std::sync::Arc;

use pyo3::buffer::PyBuffer;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList};

use crate::bar_data::{BarMatrixData, SubBarRs};
use crate::rules::ordinal_from_iso;
use crate::types::{
    CorporateActionRs, EngineConfigRs, EventMode, FillRs, FundingEventRs, FxEventRs,
    InstrumentSpecRs, IntrabarMode, LedgerEntryRs, MarketKind, OrderRs, OrderSide, PositionMode,
    PositionRs, RefPriceEventRs, SessionBoundaryRs, TaxScheduleRow, TickAuxData, TickBandRs,
    TickSchedulePhaseRs, TradeRecordRs, TriggerBasis, WarningRs, DAY_NS,
};

/// Reusable zero-allocation Quote Tick view passed to Python `on_tick(ctx, tick)`.
#[pyclass(name = "TickView")]
#[derive(Clone, Debug)]
pub struct PyTickView {
    #[pyo3(get)]
    pub ts_ns: i64,
    #[pyo3(get)]
    pub symbol_idx: usize,
    #[pyo3(get)]
    pub symbol: String,
    #[pyo3(get)]
    pub bid: f64,
    #[pyo3(get)]
    pub ask: f64,
    #[pyo3(get)]
    pub bid_size: f64,
    #[pyo3(get)]
    pub ask_size: f64,
}

#[pymethods]
impl PyTickView {
    #[getter]
    pub fn time_ms(&self) -> i64 {
        self.ts_ns / 1_000_000
    }

    #[getter]
    pub fn mid(&self) -> f64 {
        0.5 * (self.bid + self.ask)
    }

    #[getter]
    pub fn spread(&self) -> f64 {
        self.ask - self.bid
    }
}

/// Reusable zero-allocation Trade Tick view passed to Python `on_trade(ctx, trade)`.
#[pyclass(name = "TradeTickView")]
#[derive(Clone, Debug)]
pub struct PyTradeTickView {
    #[pyo3(get)]
    pub ts_ns: i64,
    #[pyo3(get)]
    pub symbol_idx: usize,
    #[pyo3(get)]
    pub symbol: String,
    #[pyo3(get)]
    pub price: f64,
    #[pyo3(get)]
    pub size: f64,
    #[pyo3(get)]
    pub side: i8,
}

#[pymethods]
impl PyTradeTickView {
    #[getter]
    pub fn time_ms(&self) -> i64 {
        self.ts_ns / 1_000_000
    }
}

/// Reusable immutable shared bar matrix handle (constructed ONCE per sweep worker chunk!).
#[pyclass(name = "RustBarMatrix")]
#[derive(Clone)]
pub struct PyBarMatrix {
    pub inner: Arc<BarMatrixData>,
}

#[pymethods]
impl PyBarMatrix {
    #[getter]
    pub fn n_bars(&self) -> usize {
        self.inner.n_bars
    }

    #[getter]
    pub fn n_symbols(&self) -> usize {
        self.inner.n_syms
    }
}

/// Copy a NumPy array (C-contiguous or strided view) via Python's buffer protocol into a Rust `Vec<T>`.
fn buf_to_vec<T: pyo3::buffer::Element + Copy>(obj: &Bound<'_, PyAny>) -> PyResult<Vec<T>> {
    let buf = PyBuffer::<T>::get(obj)?;
    buf.to_vec(obj.py())
}

fn opt_buf_to_vec<T: pyo3::buffer::Element + Copy>(
    obj: &Bound<'_, PyAny>,
    attr: &str,
) -> PyResult<Option<Vec<T>>> {
    let val = obj.getattr(attr)?;
    if val.is_none() {
        return Ok(None);
    }
    Ok(Some(buf_to_vec::<T>(&val)?))
}

fn buf_bool_to_vec(obj: &Bound<'_, PyAny>) -> PyResult<Vec<bool>> {
    if let Ok(raw) = buf_to_vec::<u8>(obj) {
        return Ok(raw.into_iter().map(|b| b != 0).collect());
    }
    // NumPy dtype=bool has PEP-3118 format '?'; zero-copy .view('uint8') exposes raw bytes
    if let Ok(u8_view) = obj.call_method1("view", ("uint8",)) {
        let raw = buf_to_vec::<u8>(&u8_view)?;
        return Ok(raw.into_iter().map(|b| b != 0).collect());
    }
    let flat = obj.call_method0("ravel")?;
    let mut out = Vec::new();
    for item in flat.try_iter()? {
        out.push(item?.is_truthy()?);
    }
    Ok(out)
}

fn opt_buf_bool_to_vec(obj: &Bound<'_, PyAny>, attr: &str) -> PyResult<Option<Vec<bool>>> {
    let val = obj.getattr(attr)?;
    if val.is_none() {
        return Ok(None);
    }
    Ok(Some(buf_bool_to_vec(&val)?))
}

/// Extract `InstrumentSpecRs` from a Python `InstrumentSpec` dataclass instance.
pub fn extract_spec(obj: &Bound<'_, PyAny>) -> PyResult<InstrumentSpecRs> {
    let market_str: String = obj.getattr("market")?.extract()?;
    let market = MarketKind::parse(&market_str).map_err(PyValueError::new_err)?;
    let mut tax_schedule = Vec::new();
    let sched_obj = obj.getattr("tax_schedule")?;
    for item in sched_obj.try_iter()? {
        let row = item?;
        let len = row.len()?;
        let start_opt: Option<String> = row.get_item(0)?.extract()?;
        let end_opt: Option<String> = row.get_item(1)?.extract()?;
        let buy_rate: f64 = row.get_item(2)?.extract()?;
        let sell_rate: f64 = row.get_item(3)?.extract()?;
        let (has_rounding, rounding_unit) = if len >= 5 {
            (true, row.get_item(4)?.extract::<Option<f64>>()?)
        } else {
            (false, None)
        };
        let start_ord = match start_opt {
            Some(ref ss) => ordinal_from_iso(ss)
                .ok_or_else(|| PyValueError::new_err(format!("Invalid tax start date: {ss}")))?,
            None => i32::MIN,
        };
        let end_ord = match end_opt {
            Some(ref es) => Some(
                ordinal_from_iso(es)
                    .ok_or_else(|| PyValueError::new_err(format!("Invalid tax end date: {es}")))?,
            ),
            None => None,
        };
        tax_schedule.push(TaxScheduleRow {
            start_ord,
            end_ord,
            buy_rate,
            sell_rate,
            has_rounding,
            rounding_unit,
        });
    }

    let mut tick_schedule = Vec::new();
    if let Ok(tick_obj) = obj.getattr("tick_schedule") {
        if !tick_obj.is_none() {
            for phase_item in tick_obj.try_iter()? {
                let phase = phase_item?;
                let start_opt: Option<String> = phase.get_item(0)?.extract()?;
                let end_opt: Option<String> = phase.get_item(1)?.extract()?;
                let inclusive_upper: bool = phase.get_item(2)?.extract()?;
                let bands_obj = phase.get_item(3)?;
                let start_ord = match start_opt {
                    Some(ref ss) => Some(ordinal_from_iso(ss).ok_or_else(|| {
                        PyValueError::new_err(format!("Invalid tick start date: {ss}"))
                    })?),
                    None => None,
                };
                let end_ord = match end_opt {
                    Some(ref es) => Some(ordinal_from_iso(es).ok_or_else(|| {
                        PyValueError::new_err(format!("Invalid tick end date: {es}"))
                    })?),
                    None => None,
                };
                let mut bands = Vec::new();
                for band_item in bands_obj.try_iter()? {
                    let b = band_item?;
                    let up_to: Option<f64> = b.get_item(0)?.extract()?;
                    let increment: f64 = b.get_item(1)?.extract()?;
                    bands.push(TickBandRs { up_to, increment });
                }
                tick_schedule.push(TickSchedulePhaseRs {
                    start_ord,
                    end_ord,
                    inclusive_upper,
                    bands,
                });
            }
        }
    }

    let sell_after_trading_days = obj
        .getattr("sell_after_trading_days")
        .and_then(|v| v.extract::<i32>())
        .unwrap_or(0);

    let cfd_margin_hedged = obj
        .getattr("cfd_margin_hedged")
        .and_then(|v| v.extract::<f64>())
        .unwrap_or(0.0);

    Ok(InstrumentSpecRs {
        symbol: obj.getattr("symbol")?.extract()?,
        instrument_id: obj.getattr("instrument_id")?.extract()?,
        market,
        asset_class: obj.getattr("asset_class")?.extract()?,
        currency: obj.getattr("currency")?.extract()?,
        timezone: obj.getattr("timezone")?.extract()?,
        day_start: obj.getattr("day_start")?.extract()?,
        calendar_id: obj.getattr("calendar_id")?.extract()?,
        min_qty: obj.getattr("min_qty")?.extract()?,
        qty_step: obj.getattr("qty_step")?.extract()?,
        odd_lot_sell_only: obj.getattr("odd_lot_sell_only")?.extract()?,
        odd_lot_sell_all: obj.getattr("odd_lot_sell_all")?.extract()?,
        price_tick: obj.getattr("price_tick")?.extract()?,
        contract_multiplier: obj.getattr("contract_multiplier")?.extract()?,
        board: obj.getattr("board")?.extract()?,
        spread_table: obj.getattr("spread_table")?.extract()?,
        sell_after_trading_days,
        tick_schedule,
        stamp_duty_enabled: obj.getattr("stamp_duty_enabled")?.extract()?,
        tax_rounding: obj.getattr("tax_rounding")?.extract()?,
        sector: obj.getattr("sector")?.extract()?,
        delisted_at_ns: obj.getattr("delisted_at_ns")?.extract()?,
        leverage: obj.getattr("leverage")?.extract()?,
        maintenance_margin_rate: obj.getattr("maintenance_margin_rate")?.extract()?,
        short_maintenance_rate: obj.getattr("short_maintenance_rate")?.extract()?,
        liquidation_enabled: obj.getattr("liquidation_enabled")?.extract()?,
        maker_fee: obj.getattr("maker_fee")?.extract()?,
        taker_fee: obj.getattr("taker_fee")?.extract()?,
        commission_rate: obj.getattr("commission_rate")?.extract()?,
        commission_per_share: obj.getattr("commission_per_share")?.extract()?,
        commission_min: obj.getattr("commission_min")?.extract()?,
        commission_max_rate: obj.getattr("commission_max_rate")?.extract()?,
        half_spread_bps: obj.getattr("half_spread_bps")?.extract()?,
        half_spread_abs: obj
            .getattr("half_spread_abs")?
            .extract::<Option<f64>>()?
            .unwrap_or(f64::NAN),
        slippage_bps: obj.getattr("slippage_bps")?.extract()?,
        impact_coeff: obj.getattr("impact_coeff")?.extract()?,
        volume_cap_pct: obj.getattr("volume_cap_pct")?.extract()?,
        limit_through_ticks: obj.getattr("limit_through_ticks")?.extract()?,
        borrow_rate_annual: obj.getattr("borrow_rate_annual")?.extract()?,
        margin_interest_rate_annual: obj.getattr("margin_interest_rate_annual")?.extract()?,
        tax_schedule,
        tax_currency: obj.getattr("tax_currency")?.extract()?,
        commission_per_lot: obj.getattr("commission_per_lot")?.extract()?,
        volume_max: obj.getattr("volume_max")?.extract()?,
        cfd_point: obj.getattr("cfd_point")?.extract()?,
        cfd_tick_value: obj.getattr("cfd_tick_value")?.extract()?,
        cfd_tick_value_currency: obj.getattr("cfd_tick_value_currency")?.extract()?,
        cfd_margin_rate: obj.getattr("cfd_margin_rate")?.extract()?,
        cfd_margin_initial: obj.getattr("cfd_margin_initial")?.extract()?,
        cfd_margin_maintenance: obj.getattr("cfd_margin_maintenance")?.extract()?,
        cfd_margin_hedged,
        cfd_spread_points: obj.getattr("cfd_spread_points")?.extract()?,
        cfd_swap_mode: obj.getattr("cfd_swap_mode")?.extract()?,
        cfd_swap_long: obj.getattr("cfd_swap_long")?.extract()?,
        cfd_swap_short: obj.getattr("cfd_swap_short")?.extract()?,
        cfd_swap_rollover_3days: obj.getattr("cfd_swap_rollover_3days")?.extract()?,
        cfd_swap_enabled: obj.getattr("cfd_swap_enabled")?.extract()?,
        cfd_currency_base: obj.getattr("cfd_currency_base")?.extract()?,
        cfd_currency_profit: obj.getattr("cfd_currency_profit")?.extract()?,
        cfd_currency_margin: obj.getattr("cfd_currency_margin")?.extract()?,
        cfd_calc_mode: obj.getattr("cfd_calc_mode")?.extract()?,
        cfd_chart_mode: obj.getattr("cfd_chart_mode")?.extract()?,
    })
}

/// Extract `EngineConfigRs` from a Python `EngineConfig` dataclass instance.
pub fn extract_config(obj: &Bound<'_, PyAny>) -> PyResult<EngineConfigRs> {
    let fill_mode: String = obj.getattr("fill_mode")?.extract()?;
    let shorting: String = obj.getattr("shorting")?.extract()?;
    let event_mode_s: String = obj
        .getattr("event_mode")
        .and_then(|v| v.extract())
        .unwrap_or_else(|_| "bars".to_string());
    let intrabar_s: String = obj
        .getattr("intrabar")
        .and_then(|v| v.extract())
        .unwrap_or_else(|_| "ohlc".to_string());
    let pos_mode_s: String = obj
        .getattr("position_mode")
        .and_then(|v| v.extract())
        .unwrap_or_else(|_| "net".to_string());
    let latency_ms: f64 = obj
        .getattr("latency_ms")
        .and_then(|v| v.extract())
        .unwrap_or(0.0);
    let throttle_ms: f64 = obj
        .getattr("throttle_ms")
        .and_then(|v| v.extract())
        .unwrap_or(0.0);
    let min_price_delta: f64 = obj
        .getattr("min_price_delta")
        .and_then(|v| v.extract())
        .unwrap_or(0.0);
    let min_trade_size: f64 = obj
        .getattr("min_trade_size")
        .and_then(|v| v.extract())
        .unwrap_or(0.0);
    let hedged_margin_mode: String = obj
        .getattr("hedged_margin_mode")
        .and_then(|v| v.extract())
        .unwrap_or_else(|_| "default".to_string());
    let max_reentry_depth: u32 = obj
        .getattr("max_reentry_depth")
        .and_then(|v| v.extract())
        .unwrap_or(crate::types::MAX_SAME_TS_REENTRY_DEPTH);

    Ok(EngineConfigRs {
        initial_capital: obj.getattr("initial_capital")?.extract()?,
        currency: obj.getattr("currency")?.extract()?,
        fill_on_close: fill_mode == "nextClose",
        shorting_allowed: shorting == "allowed",
        max_position: obj.getattr("max_position")?.extract()?,
        cost_multiple: obj.getattr("cost_multiple")?.extract()?,
        funding_enabled: obj.getattr("funding_enabled")?.extract()?,
        swap_enabled: obj.getattr("swap_enabled")?.extract()?,
        liquidation_enabled: obj.getattr("liquidation_enabled")?.extract()?,
        annualization: obj.getattr("annualization")?.extract()?,
        lightweight: obj.getattr("lightweight")?.extract()?,
        exit_at_end: obj.getattr("exit_at_end")?.extract()?,
        trade_from_bar: obj.getattr("trade_from_bar")?.extract()?,
        default_trigger_basis: TriggerBasis::from_i32(obj.getattr("default_trigger_basis")?.extract()?),
        event_mode: EventMode::parse(&event_mode_s).map_err(PyValueError::new_err)?,
        intrabar_mode: IntrabarMode::parse(&intrabar_s).map_err(PyValueError::new_err)?,
        position_mode: PositionMode::parse(&pos_mode_s).map_err(PyValueError::new_err)?,
        latency_ns: (latency_ms.max(0.0) * 1_000_000.0).round() as i64,
        throttle_ns: (throttle_ms.max(0.0) * 1_000_000.0).round() as i64,
        min_price_delta: min_price_delta.max(0.0),
        min_trade_size: min_trade_size.max(0.0),
        hedged_margin_gross: hedged_margin_mode.eq_ignore_ascii_case("gross"),
        max_reentry_depth,
    })
}

/// Build an `Arc<BarMatrixData>` from a Python `MarketData` instance via zero-copy `PyBuffer` memcpy.
pub fn extract_bar_matrix(data_obj: &Bound<'_, PyAny>) -> PyResult<Arc<BarMatrixData>> {
    let n_bars: usize = data_obj.getattr("n_bars")?.extract()?;
    let n_syms: usize = data_obj.getattr("n_symbols")?.extract()?;
    let specs_obj = data_obj.getattr("specs")?;
    let mut specs = Vec::with_capacity(n_syms);
    for item in specs_obj.try_iter()? {
        specs.push(extract_spec(&item?)?);
    }

    let open_times_ns = buf_to_vec::<i64>(&data_obj.getattr("open_times_ns")?)?;
    let close_times_ns = buf_to_vec::<i64>(&data_obj.getattr("close_times_ns")?)?;
    let known_times_ns = buf_to_vec::<i64>(&data_obj.getattr("known_times_ns")?)?;
    let session_ids = buf_to_vec::<i32>(&data_obj.getattr("session_ids")?)?;
    let daily_day_ids = buf_to_vec::<i32>(&data_obj.getattr("daily_day_ids")?)?;
    let session_ends = buf_bool_to_vec(&data_obj.getattr("session_ends")?)?;
    let raw_open = buf_to_vec::<f64>(&data_obj.getattr("raw_open")?)?;
    let raw_high = buf_to_vec::<f64>(&data_obj.getattr("raw_high")?)?;
    let raw_low = buf_to_vec::<f64>(&data_obj.getattr("raw_low")?)?;
    let raw_close = buf_to_vec::<f64>(&data_obj.getattr("raw_close")?)?;
    let raw_volume = buf_to_vec::<f64>(&data_obj.getattr("raw_volume")?)?;
    let valid = buf_bool_to_vec(&data_obj.getattr("valid")?)?;
    let all_valid: bool = data_obj.getattr("all_valid")?.extract()?;

    let bar_open_times_ns = opt_buf_to_vec::<i64>(data_obj, "bar_open_times_ns")?;
    let bar_close_times_ns = opt_buf_to_vec::<i64>(data_obj, "bar_close_times_ns")?;

    let mut cal_keys = std::collections::HashSet::new();
    for sp in &specs {
        cal_keys.insert((sp.calendar_id.clone(), sp.timezone.clone(), sp.day_start.clone()));
    }
    let is_multi_calendar = bar_open_times_ns.is_some() || cal_keys.len() > 1;
    let sym_session_ends = BarMatrixData::compute_sym_session_ends(
        n_bars,
        n_syms,
        &valid,
        &session_ids,
        &session_ends,
        is_multi_calendar,
    );

    let interest_days: HashMap<i32, i32> = data_obj.getattr("interest_days")?.extract()?;

    // Corporate actions
    let mut corporate_actions = Vec::with_capacity(n_syms);
    for sym_acts in data_obj.getattr("corporate_actions")?.try_iter()? {
        let mut list = Vec::new();
        for act in sym_acts?.try_iter()? {
            let a = act?;
            list.push(CorporateActionRs {
                symbol_idx: a.getattr("symbol_idx")?.extract()?,
                ex_date: a.getattr("ex_date")?.extract()?,
                ex_session_id: a.getattr("ex_session_id")?.extract()?,
                ex_time_ns: a.getattr("ex_time_ns")?.extract()?,
                split_ratio: a.getattr("split_ratio")?.extract()?,
                cash_dividend: a.getattr("cash_dividend")?.extract()?,
                dividend_factor: a.getattr("dividend_factor")?.extract()?,
                source: a.getattr("source")?.extract()?,
            });
        }
        corporate_actions.push(list);
    }

    // Funding events
    let mut funding_events = Vec::with_capacity(n_syms);
    for sym_evs in data_obj.getattr("funding_events")?.try_iter()? {
        let mut list = Vec::new();
        for ev in sym_evs?.try_iter()? {
            let e = ev?;
            list.push(FundingEventRs {
                symbol_idx: e.getattr("symbol_idx")?.extract()?,
                time_ns: e.getattr("time_ns")?.extract()?,
                rate: e.getattr("rate")?.extract()?,
                mark_price: e.getattr("mark_price")?.extract()?,
            });
        }
        funding_events.push(list);
    }

    // Optional magnifier bars
    let mut magnifier_bars = vec![Vec::new(); n_syms];
    if let Ok(mag_attr) = data_obj.getattr("magnifier_bars") {
        if !mag_attr.is_none() {
            for (s, sym_mags) in mag_attr.try_iter()?.enumerate() {
                if s >= n_syms {
                    break;
                }
                let mut list = Vec::new();
                for item in sym_mags?.try_iter()? {
                    let row = item?;
                    let row_len = row.len()?;
                    let open_time_ns: i64 = row.get_item(0)?.extract()?;
                    let close_time_ns: i64 = row.get_item(1)?.extract()?;
                    let open: f64 = row.get_item(2)?.extract()?;
                    let high: f64 = row.get_item(3)?.extract()?;
                    let low: f64 = row.get_item(4)?.extract()?;
                    let close: f64 = row.get_item(5)?.extract()?;
                    let volume: f64 = row.get_item(6)?.extract()?;
                    let opt_f64 = |idx: usize| -> PyResult<f64> {
                        if idx < row_len {
                            let elem = row.get_item(idx)?;
                            if elem.is_none() {
                                Ok(f64::NAN)
                            } else {
                                elem.extract::<f64>()
                            }
                        } else {
                            Ok(f64::NAN)
                        }
                    };
                    list.push(SubBarRs {
                        open_time_ns,
                        close_time_ns,
                        open,
                        high,
                        low,
                        close,
                        volume,
                        mark_open: opt_f64(7)?,
                        mark_high: opt_f64(8)?,
                        mark_low: opt_f64(9)?,
                        mark_close: opt_f64(10)?,
                        index_open: opt_f64(11)?,
                        index_high: opt_f64(12)?,
                        index_low: opt_f64(13)?,
                        index_close: opt_f64(14)?,
                    });
                }
                magnifier_bars[s] = list;
            }
        }
    }

    Ok(Arc::new(BarMatrixData {
        n_bars,
        n_syms,
        specs,
        open_times_ns,
        close_times_ns,
        known_times_ns,
        session_ids,
        daily_day_ids,
        session_ends,
        sym_session_ends,
        raw_open,
        raw_high,
        raw_low,
        raw_close,
        raw_volume,
        valid,
        all_valid,
        mark_open: opt_buf_to_vec::<f64>(data_obj, "mark_open")?,
        mark_high: opt_buf_to_vec::<f64>(data_obj, "mark_high")?,
        mark_low: opt_buf_to_vec::<f64>(data_obj, "mark_low")?,
        mark_close: opt_buf_to_vec::<f64>(data_obj, "mark_close")?,
        index_open: opt_buf_to_vec::<f64>(data_obj, "index_open")?,
        index_high: opt_buf_to_vec::<f64>(data_obj, "index_high")?,
        index_low: opt_buf_to_vec::<f64>(data_obj, "index_low")?,
        index_close: opt_buf_to_vec::<f64>(data_obj, "index_close")?,
        lower_limit: opt_buf_to_vec::<f64>(data_obj, "lower_limit")?,
        upper_limit: opt_buf_to_vec::<f64>(data_obj, "upper_limit")?,
        impact_vol: opt_buf_to_vec::<f64>(data_obj, "impact_vol")?,
        impact_adv: opt_buf_to_vec::<f64>(data_obj, "impact_adv")?,
        bar_open_times_ns,
        bar_close_times_ns,
        fx_rates: opt_buf_to_vec::<f64>(data_obj, "fx_rates")?,
        tax_fx_rates: opt_buf_to_vec::<f64>(data_obj, "tax_fx_rates")?,
        margin_fx_rates: opt_buf_to_vec::<f64>(data_obj, "margin_fx_rates")?,
        membership: opt_buf_bool_to_vec(data_obj, "membership")?,
        is_multi_calendar,
        interest_days,
        corporate_actions,
        funding_events,
        magnifier_bars,
    }))
}

/// Convert Rust `OrderRs` into a Python dict (converted into `Order` by thin Python bridge or used directly).
pub fn order_to_py_dict<'py>(py: Python<'py>, o: &OrderRs) -> PyResult<Bound<'py, PyDict>> {
    let d = PyDict::new(py);
    d.set_item("order_id", o.order_id)?;
    d.set_item("symbol_idx", o.symbol_idx)?;
    d.set_item("symbol", &o.symbol)?;
    d.set_item("side", o.side as i8)?;
    d.set_item("position_side", o.position_side as i8)?;
    d.set_item("position_id", o.position_id)?;
    d.set_item("order_type", o.order_type as u8)?;
    d.set_item("qty", o.qty)?;
    d.set_item("filled_qty", o.filled_qty)?;
    d.set_item("limit_price", o.limit_price)?;
    d.set_item("trigger_price", o.trigger_price)?;
    d.set_item("trail_offset", o.trail_offset)?;
    d.set_item("trail_pct", o.trail_pct)?;
    d.set_item("post_only", o.post_only)?;
    d.set_item("tif", o.tif as u8)?;
    d.set_item("reduce_only", o.reduce_only)?;
    d.set_item("trigger_basis", o.trigger_basis as u8)?;
    d.set_item("status", o.status as u8)?;
    d.set_item("created_bar", o.created_bar)?;
    d.set_item("active_bar", o.active_bar)?;
    d.set_item("created_time_ns", o.created_time_ns)?;
    d.set_item("activate_time_ns", o.activate_time_ns)?;
    d.set_item("filled_bar", o.filled_bar)?;
    d.set_item("filled_time_ns", o.filled_time_ns)?;
    d.set_item("avg_fill_price", o.avg_fill_price)?;
    d.set_item("tag", &o.tag)?;
    d.set_item("reason", &o.reason)?;
    d.set_item("oco_group", o.oco_group)?;
    d.set_item("parent_id", o.parent_id)?;
    d.set_item("stop_loss", o.stop_loss)?;
    d.set_item("take_profit", o.take_profit)?;
    d.set_item("stop_limit_price", o.stop_limit_price)?;
    d.set_item("stop_trigger_basis", o.stop_trigger_basis as u8)?;
    d.set_item("is_strategy_risk_order", o.is_strategy_risk_order)?;
    d.set_item("fill_on", if o.fill_on_close { "nextClose" } else { "nextOpen" })?;
    d.set_item("is_full_close", o.is_full_close)?;
    d.set_item("is_delisting_exit", o.is_delisting_exit)?;
    d.set_item("is_liquidation", o.is_liquidation)?;
    d.set_item("converted_from_stop_limit", o.converted_from_stop_limit)?;
    Ok(d)
}

pub fn fill_to_py_dict<'py>(py: Python<'py>, f: &FillRs) -> PyResult<Bound<'py, PyDict>> {
    let d = PyDict::new(py);
    d.set_item("fill_id", f.fill_id)?;
    d.set_item("order_id", f.order_id)?;
    d.set_item("position_id", f.position_id)?;
    d.set_item("symbol_idx", f.symbol_idx)?;
    d.set_item("symbol", &f.symbol)?;
    d.set_item("side", f.side as i8)?;
    d.set_item("position_side", f.position_side as i8)?;
    d.set_item("qty", f.qty)?;
    d.set_item("price", f.price)?;
    d.set_item("base_price", f.base_price)?;
    d.set_item("bar_idx", f.bar_idx)?;
    d.set_item("bar_open_time_ns", f.bar_open_time_ns)?;
    d.set_item("fill_time_ns", f.fill_time_ns)?;
    d.set_item("fee", f.fee)?;
    d.set_item("tax", f.tax)?;
    d.set_item("spread_cost", f.spread_cost)?;
    d.set_item("impact_cost", f.impact_cost)?;
    d.set_item("tag", &f.tag)?;
    d.set_item("is_liquidation", f.is_liquidation)?;
    d.set_item("fx_rate", f.fx_rate)?;
    Ok(d)
}

pub fn position_to_py_dict<'py>(py: Python<'py>, p: &PositionRs) -> PyResult<Bound<'py, PyDict>> {
    let d = PyDict::new(py);
    d.set_item("position_id", p.position_id)?;
    d.set_item("symbol_idx", p.symbol_idx)?;
    d.set_item("symbol", &p.symbol)?;
    d.set_item("position_side", p.position_side as i8)?;
    d.set_item("qty", p.qty)?;
    d.set_item("avg_entry_price", p.avg_entry_price)?;
    d.set_item("cost_basis", p.cost_basis)?;
    d.set_item("sellable_qty", p.sellable_qty)?;
    d.set_item("locked_short_proceeds", p.locked_short_proceeds)?;
    d.set_item("entry_bar", p.entry_bar)?;
    d.set_item("entry_bar_open_ns", p.entry_bar_open_ns)?;
    d.set_item("entry_time_ns", p.entry_time_ns)?;
    d.set_item("peak_qty", p.peak_qty)?;
    d.set_item("mae", p.mae)?;
    d.set_item("mfe", p.mfe)?;
    d.set_item("last_valid_price", p.last_valid_price)?;
    d.set_item("entry_tag", &p.entry_tag)?;
    d.set_item("sl_order_id", p.sl_order_id)?;
    d.set_item("tp_order_id", p.tp_order_id)?;
    d.set_item("trade_fees", p.trade_fees)?;
    d.set_item("trade_tax", p.trade_tax)?;
    d.set_item("trade_spread", p.trade_spread)?;
    d.set_item("trade_impact", p.trade_impact)?;
    d.set_item("trade_funding", p.trade_funding)?;
    d.set_item("trade_swap", p.trade_swap)?;
    d.set_item("trade_borrow", p.trade_borrow)?;
    d.set_item("trade_dividends", p.trade_dividends)?;
    d.set_item("trade_cash_in_lieu", p.trade_cash_in_lieu)?;
    d.set_item("trade_realized_partial", p.trade_realized_partial)?;
    Ok(d)
}

pub fn trade_to_py_dict<'py>(py: Python<'py>, tr: &TradeRecordRs) -> PyResult<Bound<'py, PyDict>> {
    let d = PyDict::new(py);
    d.set_item("trade_id", tr.trade_id)?;
    d.set_item("position_id", tr.position_id)?;
    d.set_item("symbol_idx", tr.symbol_idx)?;
    d.set_item("symbol", &tr.symbol)?;
    d.set_item("instrument_id", &tr.instrument_id)?;
    d.set_item("side", &tr.side)?;
    d.set_item("entry_bar", tr.entry_bar)?;
    d.set_item("exit_bar", tr.exit_bar)?;
    d.set_item("entry_time_ns", tr.entry_time_ns)?;
    d.set_item("exit_time_ns", tr.exit_time_ns)?;
    d.set_item("entry_price", tr.entry_price)?;
    d.set_item("exit_price", tr.exit_price)?;
    d.set_item("mark_price", tr.mark_price)?;
    d.set_item("qty", tr.qty)?;
    d.set_item("pnl", tr.pnl)?;
    d.set_item("ret", tr.ret)?;
    d.set_item("fees", tr.fees)?;
    d.set_item("spread", tr.spread)?;
    d.set_item("impact", tr.impact)?;
    d.set_item("funding", tr.funding)?;
    d.set_item("borrow", tr.borrow)?;
    d.set_item("dividends", tr.dividends)?;
    d.set_item("cash_in_lieu", tr.cash_in_lieu)?;
    d.set_item("mae", tr.mae)?;
    d.set_item("mfe", tr.mfe)?;
    d.set_item("bars", tr.bars)?;
    d.set_item("days", tr.days)?;
    d.set_item("exit_by", &tr.exit_by)?;
    d.set_item("swap", tr.swap)?;
    d.set_item("tax", tr.tax)?;
    Ok(d)
}

pub fn ledger_to_py_dict<'py>(py: Python<'py>, l: &LedgerEntryRs) -> PyResult<Bound<'py, PyDict>> {
    let d = PyDict::new(py);
    d.set_item("time_ns", l.time_ns)?;
    d.set_item("bar_idx", l.bar_idx)?;
    d.set_item("symbol_idx", l.symbol_idx)?;
    d.set_item("symbol", &l.symbol)?;
    d.set_item("kind", &l.kind)?;
    d.set_item("amount", l.amount)?;
    d.set_item("currency", &l.currency)?;
    d.set_item("rate", l.rate)?;
    d.set_item("detail", &l.detail)?;
    Ok(d)
}

pub fn warning_to_py_dict<'py>(py: Python<'py>, w: &WarningRs) -> PyResult<Bound<'py, PyDict>> {
    let d = PyDict::new(py);
    d.set_item("code", &w.code)?;
    d.set_item("severity", &w.severity)?;
    d.set_item("message", &w.message)?;
    if let Some(ref sym) = w.symbol {
        d.set_item("symbol", sym)?;
    }
    if let Some(b) = w.bar {
        d.set_item("bar", b)?;
    }
    if let Some(t) = w.time_ms {
        d.set_item("timeMs", t)?;
    }
    if let Some(st) = w.stale_trading_days {
        d.set_item("staleTradingDays", st)?;
    }
    if let Some(def) = w.deficit {
        d.set_item("deficit", def)?;
    }
    if let Some(sf) = w.stop_first {
        d.set_item("stopFirst", sf)?;
    }
    if let Some(je) = w.joint_extremes {
        d.set_item("jointExtremes", je)?;
    }
    if let Some(ha) = w.hedged_ohlc_ambiguity {
        d.set_item("hedgedOhlcAmbiguity", ha)?;
    }
    Ok(d)
}

pub fn py_list_orders<'py>(py: Python<'py>, items: &[OrderRs]) -> PyResult<Bound<'py, PyList>> {
    let out = PyList::empty(py);
    for o in items {
        out.append(order_to_py_dict(py, o)?)?;
    }
    Ok(out)
}

pub fn py_list_fills<'py>(py: Python<'py>, items: &[FillRs]) -> PyResult<Bound<'py, PyList>> {
    let out = PyList::empty(py);
    for f in items {
        out.append(fill_to_py_dict(py, f)?)?;
    }
    Ok(out)
}

pub fn py_list_trades<'py>(py: Python<'py>, items: &[TradeRecordRs]) -> PyResult<Bound<'py, PyList>> {
    let out = PyList::empty(py);
    for t in items {
        out.append(trade_to_py_dict(py, t)?)?;
    }
    Ok(out)
}

pub fn py_list_ledger<'py>(py: Python<'py>, items: &[LedgerEntryRs]) -> PyResult<Bound<'py, PyList>> {
    let out = PyList::empty(py);
    for l in items {
        out.append(ledger_to_py_dict(py, l)?)?;
    }
    Ok(out)
}

pub fn py_list_warnings<'py>(py: Python<'py>, items: &[WarningRs]) -> PyResult<Bound<'py, PyList>> {
    let out = PyList::empty(py);
    for w in items {
        out.append(warning_to_py_dict(py, w)?)?;
    }
    Ok(out)
}

/// Helper reading either a dict key or object attribute from a Python item.
fn get_field<'py>(item: &Bound<'py, PyAny>, keys: &[&str]) -> PyResult<Option<Bound<'py, PyAny>>> {
    if let Ok(d) = item.downcast::<PyDict>() {
        for k in keys {
            if let Some(v) = d.get_item(*k)? {
                return Ok(Some(v));
            }
        }
        return Ok(None);
    }
    for k in keys {
        if let Ok(v) = item.getattr(*k) {
            return Ok(Some(v));
        }
    }
    Ok(None)
}

fn is_single_event_item(item: &Bound<'_, PyAny>) -> bool {
    if item.is_instance_of::<PyDict>() {
        return true;
    }
    item.hasattr("time_ns").unwrap_or(false)
        || item.hasattr("ts_ns").unwrap_or(false)
        || item.hasattr("ex_date").unwrap_or(false)
        || item.hasattr("ex_session_id").unwrap_or(false)
        || item.hasattr("ex_time_ns").unwrap_or(false)
}

fn for_each_sym_event<'py, F>(
    opt_seq: Option<&Bound<'py, PyAny>>,
    n_syms: usize,
    mut visit: F,
) -> PyResult<()>
where
    F: FnMut(usize, &Bound<'py, PyAny>) -> PyResult<()>,
{
    let Some(seq) = opt_seq else {
        return Ok(());
    };
    if seq.is_none() {
        return Ok(());
    }
    for (outer_idx, raw_item) in seq.try_iter()?.enumerate() {
        let item = raw_item?;
        if is_single_event_item(&item) {
            let s: usize = match get_field(&item, &["symbol_idx", "symbolIdx"])? {
                Some(v) if !v.is_none() => v.extract()?,
                _ => 0,
            };
            if s < n_syms {
                visit(s, &item)?;
            }
        } else if outer_idx < n_syms {
            for inner in item.try_iter()? {
                let ev = inner?;
                let s: usize = match get_field(&ev, &["symbol_idx", "symbolIdx"])? {
                    Some(v) if !v.is_none() => v.extract()?,
                    _ => outer_idx,
                };
                if s < n_syms {
                    visit(s, &ev)?;
                }
            }
        }
    }
    Ok(())
}

/// Extract optional auxiliary accounting/lifecycle event tables for pure Tick / Trade mode.
#[allow(clippy::too_many_arguments)]
pub fn extract_tick_aux_data(
    n_syms: usize,
    fx_events: Option<&Bound<'_, PyAny>>,
    funding_events: Option<&Bound<'_, PyAny>>,
    corporate_actions: Option<&Bound<'_, PyAny>>,
    session_boundaries: Option<&Bound<'_, PyAny>>,
    mark_events: Option<&Bound<'_, PyAny>>,
    index_events: Option<&Bound<'_, PyAny>>,
) -> PyResult<TickAuxData> {
    let mut aux = TickAuxData::empty(n_syms);

    for_each_sym_event(fx_events, n_syms, |s, item| {
        let time_ns: i64 = get_field(item, &["time_ns", "ts_ns", "timeNs"])?
            .ok_or_else(|| PyValueError::new_err("fx_event missing 'time_ns'"))?
            .extract()?;
        let fx_rate: f64 = get_field(item, &["fx_rate", "rate", "fxRate"])?
            .ok_or_else(|| PyValueError::new_err("fx_event missing 'fx_rate'"))?
            .extract()?;
        let tax_fx_rate: Option<f64> = match get_field(item, &["tax_fx_rate", "taxFxRate"])? {
            Some(v) if !v.is_none() => Some(v.extract()?),
            _ => None,
        };
        let margin_fx_rate: Option<f64> =
            match get_field(item, &["margin_fx_rate", "marginFxRate"])? {
                Some(v) if !v.is_none() => Some(v.extract()?),
                _ => None,
            };
        aux.fx_events[s].push(FxEventRs {
            symbol_idx: s,
            time_ns,
            fx_rate,
            tax_fx_rate,
            margin_fx_rate,
        });
        Ok(())
    })?;

    for_each_sym_event(funding_events, n_syms, |s, item| {
        let time_ns: i64 = get_field(item, &["time_ns", "ts_ns", "timeNs"])?
            .ok_or_else(|| PyValueError::new_err("funding_event missing 'time_ns'"))?
            .extract()?;
        let rate: f64 = get_field(item, &["rate"])?
            .ok_or_else(|| PyValueError::new_err("funding_event missing 'rate'"))?
            .extract()?;
        let mark_price: f64 = match get_field(item, &["mark_price", "markPrice"])? {
            Some(v) if !v.is_none() => v.extract()?,
            _ => f64::NAN,
        };
        aux.funding_events[s].push(FundingEventRs {
            symbol_idx: s,
            time_ns,
            rate,
            mark_price,
        });
        Ok(())
    })?;

    for_each_sym_event(corporate_actions, n_syms, |s, item| {
        let ex_date: String = match get_field(item, &["ex_date", "exDate"])? {
            Some(v) if !v.is_none() => v.extract()?,
            _ => String::new(),
        };
        let ex_time_ns_raw: i64 = match get_field(item, &["ex_time_ns", "exTimeNs", "time_ns", "ts_ns"])? {
            Some(v) if !v.is_none() => v.extract()?,
            _ => 0,
        };
        let ex_session_id: i32 = match get_field(item, &["ex_session_id", "exSessionId"])? {
            Some(v) if !v.is_none() => v.extract()?,
            _ => ordinal_from_iso(&ex_date)
                .unwrap_or_else(|| (ex_time_ns_raw.div_euclid(DAY_NS) + 719_163) as i32),
        };
        let ex_time_ns = if ex_time_ns_raw > 0 {
            ex_time_ns_raw
        } else {
            (ex_session_id as i64 - 719_163).saturating_mul(DAY_NS)
        };
        let split_ratio: f64 = match get_field(item, &["split_ratio", "splitRatio"])? {
            Some(v) if !v.is_none() => v.extract()?,
            _ => 1.0,
        };
        let cash_dividend: f64 = match get_field(item, &["cash_dividend", "cashDividend"])? {
            Some(v) if !v.is_none() => v.extract()?,
            _ => 0.0,
        };
        let dividend_factor: f64 = match get_field(item, &["dividend_factor", "dividendFactor"])? {
            Some(v) if !v.is_none() => v.extract()?,
            _ => 1.0,
        };
        let source: String = match get_field(item, &["source"])? {
            Some(v) if !v.is_none() => v.extract()?,
            _ => String::new(),
        };
        aux.corporate_actions[s].push(CorporateActionRs {
            symbol_idx: s,
            ex_date,
            ex_session_id,
            ex_time_ns,
            split_ratio,
            cash_dividend,
            dividend_factor,
            source,
        });
        Ok(())
    })?;

    for_each_sym_event(session_boundaries, n_syms, |s, item| {
        let time_ns: i64 = get_field(item, &["time_ns", "ts_ns", "timeNs"])?
            .ok_or_else(|| PyValueError::new_err("session_boundary missing 'time_ns'"))?
            .extract()?;
        let session_id: i32 = match get_field(item, &["session_id", "sessionId"])? {
            Some(v) if !v.is_none() => v.extract()?,
            _ => (time_ns.div_euclid(DAY_NS) + 719_163) as i32,
        };
        let is_open: bool = if let Some(v) = get_field(item, &["is_open", "isOpen"])? {
            if !v.is_none() {
                v.extract()?
            } else {
                true
            }
        } else if let Some(v) = get_field(item, &["kind"])? {
            let k: String = v.extract()?;
            k.trim().eq_ignore_ascii_case("open")
        } else {
            return Err(PyValueError::new_err(
                "session_boundary requires 'is_open' (bool) or 'kind' ('open'|'close')",
            ));
        };
        let interest_days: i32 = match get_field(item, &["interest_days", "interestDays"])? {
            Some(v) if !v.is_none() => v.extract()?,
            _ => 1,
        };
        aux.session_boundaries[s].push(SessionBoundaryRs {
            symbol_idx: s,
            time_ns,
            session_id,
            is_open,
            interest_days: interest_days.max(1),
        });
        Ok(())
    })?;

    for_each_sym_event(mark_events, n_syms, |s, item| {
        let time_ns: i64 = get_field(item, &["time_ns", "ts_ns", "timeNs"])?
            .ok_or_else(|| PyValueError::new_err("mark_event missing 'time_ns'"))?
            .extract()?;
        let price: f64 = get_field(item, &["price", "mark_price", "markPrice", "close"])?
            .ok_or_else(|| PyValueError::new_err("mark_event missing 'price'"))?
            .extract()?;
        if price.is_finite() && price > 0.0 {
            aux.mark_events[s].push(RefPriceEventRs {
                symbol_idx: s,
                time_ns,
                price,
            });
        }
        Ok(())
    })?;

    for_each_sym_event(index_events, n_syms, |s, item| {
        let time_ns: i64 = get_field(item, &["time_ns", "ts_ns", "timeNs"])?
            .ok_or_else(|| PyValueError::new_err("index_event missing 'time_ns'"))?
            .extract()?;
        let price: f64 = get_field(item, &["price", "index_price", "indexPrice", "close"])?
            .ok_or_else(|| PyValueError::new_err("index_event missing 'price'"))?
            .extract()?;
        if price.is_finite() && price > 0.0 {
            aux.index_events[s].push(RefPriceEventRs {
                symbol_idx: s,
                time_ns,
                price,
            });
        }
        Ok(())
    })?;

    for s in 0..n_syms {
        aux.fx_events[s].sort_by_key(|e| e.time_ns);
        aux.funding_events[s].sort_by_key(|e| e.time_ns);
        aux.corporate_actions[s].sort_by_key(|e| (e.ex_time_ns, e.ex_session_id));
        aux.session_boundaries[s].sort_by_key(|e| (e.time_ns, !e.is_open));
        aux.mark_events[s].sort_by_key(|e| e.time_ns);
        aux.index_events[s].sort_by_key(|e| e.time_ns);
    }

    Ok(aux)
}

/// Parse Python Fill/Order/Trade/Ledger objects for direct G6 Parquet writing from Python.
pub fn extract_fill_rs(obj: &Bound<'_, PyAny>, instrument_id_fallback: &str) -> PyResult<FillRs> {
    let side_i: i32 = obj.getattr("side")?.extract()?;
    let side = OrderSide::from_i32(side_i).unwrap_or(OrderSide::Buy);
    let pside_i: i32 = obj.getattr("position_side")?.extract()?;
    let pid: u64 = obj.getattr("position_id").and_then(|v| v.extract()).unwrap_or(0);
    let sym: String = obj.getattr("symbol")?.extract()?;
    Ok(FillRs {
        fill_id: obj.getattr("fill_id")?.extract()?,
        order_id: obj.getattr("order_id")?.extract()?,
        position_id: pid,
        symbol_idx: obj.getattr("symbol_idx")?.extract()?,
        symbol: sym,
        instrument_id: instrument_id_fallback.to_string(),
        side,
        position_side: crate::types::PositionSide::from_i32(pside_i),
        qty: obj.getattr("qty")?.extract()?,
        price: obj.getattr("price")?.extract()?,
        base_price: obj.getattr("base_price")?.extract()?,
        bar_idx: obj.getattr("bar_idx")?.extract()?,
        bar_open_time_ns: obj.getattr("bar_open_time_ns")?.extract()?,
        fill_time_ns: obj.getattr("fill_time_ns")?.extract()?,
        fee: obj.getattr("fee")?.extract()?,
        tax: obj.getattr("tax")?.extract()?,
        spread_cost: obj.getattr("spread_cost")?.extract()?,
        impact_cost: obj.getattr("impact_cost")?.extract()?,
        tag: obj.getattr("tag")?.extract()?,
        is_liquidation: obj.getattr("is_liquidation")?.extract()?,
        fx_rate: obj
            .getattr("fx_rate")
            .and_then(|v| v.extract::<f64>())
            .ok()
            .filter(|v| v.is_finite() && *v > 0.0)
            .unwrap_or(1.0),
    })
}
