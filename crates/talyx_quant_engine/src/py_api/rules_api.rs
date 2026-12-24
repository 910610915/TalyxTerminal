//! Standalone single-source-of-truth market rules PyO3 functions.
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

use crate::py_bridge::extract_spec;
use crate::rules::{
    allowed_position_modes, capital_model_for, commission_and_tax, compute_mt5_swap_cash_delta,
    count_mt5_rollover_days, iso_from_ordinal, ordinal_from_iso, round_qty, round_to_tick,
    tax_rounding, tick_size, validate_position_mode, TickRoundMode,
};
use crate::types::{MarketKind, OrderSide, PositionMode};

#[pyfunction]
#[pyo3(signature = (price, tick, mode="nearest"))]
fn py_round_to_tick(price: f64, tick: f64, mode: &str) -> f64 {
    let m = match mode {
        "ceil" => TickRoundMode::Ceil,
        "floor" => TickRoundMode::Floor,
        _ => TickRoundMode::Nearest,
    };
    round_to_tick(price, tick, m)
}

#[pyfunction]
#[pyo3(signature = (spec, shorting_allowed=false, leverage=None))]
fn py_capital_model(
    spec: &Bound<'_, PyAny>,
    shorting_allowed: bool,
    leverage: Option<f64>,
) -> PyResult<&'static str> {
    let mut sp = extract_spec(spec)?;
    if let Some(lev) = leverage {
        sp.leverage = lev;
    }
    Ok(capital_model_for(&sp, shorting_allowed).as_str())
}

#[pyfunction]
fn py_tick_size(spec: &Bound<'_, PyAny>, price: f64, day_iso: &str) -> PyResult<f64> {
    let sp = extract_spec(spec)?;
    let ord = ordinal_from_iso(day_iso)
        .ok_or_else(|| PyValueError::new_err(format!("Invalid ISO date: {day_iso}")))?;
    Ok(tick_size(&sp, price, ord))
}

#[pyfunction]
#[pyo3(signature = (spec, raw_qty, is_full_close=false, current_pos_qty=0.0, side=1))]
fn py_round_qty(
    spec: &Bound<'_, PyAny>,
    raw_qty: f64,
    is_full_close: bool,
    current_pos_qty: f64,
    side: i32,
) -> PyResult<(f64, &'static str)> {
    let sp = extract_spec(spec)?;
    let side_e = OrderSide::from_i32(side)
        .ok_or_else(|| PyValueError::new_err(format!("Invalid side: {side}")))?;
    let (q, reason) = round_qty(&sp, raw_qty, is_full_close, current_pos_qty, side_e);
    Ok((q, reason.unwrap_or("")))
}

#[pyfunction]
fn py_tax_rounding(spec: &Bound<'_, PyAny>, day_iso: &str) -> PyResult<Option<f64>> {
    let sp = extract_spec(spec)?;
    let ord = ordinal_from_iso(day_iso)
        .ok_or_else(|| PyValueError::new_err(format!("Invalid ISO date: {day_iso}")))?;
    Ok(tax_rounding(&sp, ord))
}

#[pyfunction]
#[pyo3(signature = (spec, side, qty, exec_price, day_iso, is_maker=false, cost_multiple=1.0))]
#[allow(clippy::too_many_arguments)]
fn py_commission_and_tax(
    spec: &Bound<'_, PyAny>,
    side: i32,
    qty: f64,
    exec_price: f64,
    day_iso: &str,
    is_maker: bool,
    cost_multiple: f64,
) -> PyResult<(f64, f64)> {
    let sp = extract_spec(spec)?;
    let side_e = OrderSide::from_i32(side)
        .ok_or_else(|| PyValueError::new_err(format!("Invalid side: {side}")))?;
    let ord = ordinal_from_iso(day_iso)
        .ok_or_else(|| PyValueError::new_err(format!("Invalid ISO date: {day_iso}")))?;
    Ok(commission_and_tax(
        &sp,
        side_e,
        qty,
        exec_price,
        ord,
        is_maker,
        cost_multiple,
    ))
}

#[pyfunction]
fn py_allowed_position_modes(market: &str) -> PyResult<Vec<String>> {
    let mk = MarketKind::parse(market).map_err(PyValueError::new_err)?;
    Ok(allowed_position_modes(mk)
        .iter()
        .map(|m| m.as_str().to_string())
        .collect())
}

#[pyfunction]
fn py_validate_position_mode(market: &str, mode: &str) -> PyResult<()> {
    let mk = MarketKind::parse(market).map_err(PyValueError::new_err)?;
    let pm = PositionMode::parse(mode).map_err(PyValueError::new_err)?;
    validate_position_mode(mk, pm).map_err(PyValueError::new_err)
}

#[pyfunction]
#[pyo3(signature = (spec, qty, current_price, avg_entry_price, rollover_days, fx_rate=1.0, account_currency="", margin_fx_rate=None, deposit_fx_rate=None))]
#[allow(clippy::too_many_arguments)]
fn py_compute_mt5_swap_cash_delta(
    spec: &Bound<'_, PyAny>,
    qty: f64,
    current_price: f64,
    avg_entry_price: f64,
    rollover_days: i32,
    fx_rate: f64,
    account_currency: &str,
    margin_fx_rate: Option<f64>,
    deposit_fx_rate: Option<f64>,
) -> PyResult<f64> {
    let sp = extract_spec(spec)?;
    Ok(compute_mt5_swap_cash_delta(
        &sp,
        qty,
        current_price,
        avg_entry_price,
        rollover_days,
        fx_rate,
        account_currency,
        margin_fx_rate,
        deposit_fx_rate,
    ))
}

#[pyfunction]
fn py_count_mt5_rollover_days(prev_ord: i32, curr_ord: i32, triple_dow: i32) -> i32 {
    count_mt5_rollover_days(prev_ord, curr_ord, triple_dow)
}

#[pyfunction]
fn py_ordinal_from_iso(iso: &str) -> PyResult<i32> {
    ordinal_from_iso(iso).ok_or_else(|| PyValueError::new_err(format!("Invalid date: {iso}")))
}

#[pyfunction]
fn py_iso_from_ordinal(ord: i32) -> String {
    iso_from_ordinal(ord)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(py_round_to_tick, m)?)?;
    m.add_function(wrap_pyfunction!(py_capital_model, m)?)?;
    m.add_function(wrap_pyfunction!(py_tick_size, m)?)?;
    m.add_function(wrap_pyfunction!(py_round_qty, m)?)?;
    m.add_function(wrap_pyfunction!(py_tax_rounding, m)?)?;
    m.add_function(wrap_pyfunction!(py_commission_and_tax, m)?)?;
    m.add_function(wrap_pyfunction!(py_allowed_position_modes, m)?)?;
    m.add_function(wrap_pyfunction!(py_validate_position_mode, m)?)?;
    m.add_function(wrap_pyfunction!(py_compute_mt5_swap_cash_delta, m)?)?;
    m.add_function(wrap_pyfunction!(py_count_mt5_rollover_days, m)?)?;
    m.add_function(wrap_pyfunction!(py_ordinal_from_iso, m)?)?;
    m.add_function(wrap_pyfunction!(py_iso_from_ordinal, m)?)?;
    Ok(())
}
