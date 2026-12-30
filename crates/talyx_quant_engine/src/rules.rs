//! Parameterized Market Rules (`InstrumentRules`) for ALL 8 TALYX markets.
//!
//! Covers CN, US, HK, TW, CRYPTO_SPOT, CRYPTO_PERP, FX, and MT5_CFD with exact
//! `f64::round_ties_even()` banker's rounding matching Python's `round()`.
use crate::types::{
    CapitalModel, InstrumentSpecRs, MarketKind, OrderSide, PositionMode, TaxScheduleRow,
    TickSchedulePhaseRs,
};

const EPOCH_ORD: i32 = 719_163; // 1970-01-01 in Python date.toordinal()

/// Convert Gregorian `(year, month, day)` to Python `date.toordinal()` (1 = 0001-01-01).
#[inline]
pub fn ordinal_from_ymd(year: i32, month: u32, day: u32) -> i32 {
    let y = if month <= 2 { year - 1 } else { year };
    let era = if y >= 0 { y } else { y - 399 } / 400;
    let yoe = (y - era * 400) as u32;
    let m_adj = if month > 2 { month - 3 } else { month + 9 };
    let doy = (153 * m_adj + 2) / 5 + day - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + doe as i32 - 719_468 + EPOCH_ORD
}

/// Parse `"YYYY-MM-DD"` (prefix) into Python `date.toordinal()`.
pub fn ordinal_from_iso(iso: &str) -> Option<i32> {
    let bytes = iso.as_bytes();
    if bytes.len() < 10 || bytes[4] != b'-' || bytes[7] != b'-' {
        return None;
    }
    let y: i32 = iso[0..4].parse().ok()?;
    let m: u32 = iso[5..7].parse().ok()?;
    let d: u32 = iso[8..10].parse().ok()?;
    Some(ordinal_from_ymd(y, m, d))
}

/// Convert Python `date.toordinal()` into `"YYYY-MM-DD"`.
pub fn iso_from_ordinal(ord: i32) -> String {
    let z = (ord - EPOCH_ORD) + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = (z - era * 146_097) as u32;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let mut y = yoe as i32 + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    if m <= 2 {
        y += 1;
    }
    format!("{y:04}-{m:02}-{d:02}")
}

/// MT5 day-of-week from Python `date.toordinal()`: 0=Sun, 1=Mon, ..., 6=Sat.
#[inline]
pub fn mt5_dow_from_ordinal(ord: i32) -> i32 {
    ord.rem_euclid(7)
}

/// Normalize currency aliases matching Python `_norm_ccy`.
pub fn norm_ccy(code: &str) -> String {
    let c = code.trim().to_ascii_uppercase();
    match c.as_str() {
        "USDT" | "USDC" | "BUSD" => "USD".to_string(),
        _ => c,
    }
}

/// Round to 9 decimal places with banker's rounding (matching Python `round(x, 9)`).
#[inline]
pub fn round_9(price: f64) -> f64 {
    (price * 1e9).round_ties_even() / 1e9
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum TickRoundMode {
    Nearest,
    Ceil,
    Floor,
}

/// Relative ULP tolerance multiplier for step-grid floor/ceil and float boundary checks.
/// Scales proportionally with magnitude so large values (e.g. BTC $100,000 / 0.01) never drop
/// a step from binary rounding drift while sub-1e-10 quantities (e.g. 1e-11) are never swallowed.
const STEP_ULP_MULT: f64 = 64.0;

#[inline]
pub fn rel_tol(mag: f64) -> f64 {
    STEP_ULP_MULT * f64::EPSILON * mag.abs()
}

#[inline]
pub fn step_ulp_tol(scale_steps: f64) -> f64 {
    (STEP_ULP_MULT * f64::EPSILON * scale_steps.abs().max(1.0)).min(0.25)
}

#[inline]
pub fn safe_floor_steps(scaled: f64, scale_ref: f64) -> f64 {
    (scaled + step_ulp_tol(scaled.abs().max(scale_ref.abs()))).floor()
}

#[inline]
pub fn safe_ceil_steps(scaled: f64, scale_ref: f64) -> f64 {
    (scaled - step_ulp_tol(scaled.abs().max(scale_ref.abs()))).ceil()
}

/// Return exact integer reciprocal `inv` when `step` is `1 / inv` (e.g. 0.01 -> 100, 0.001 -> 1000,
/// 1e-11 -> 1e11) so `k / inv` yields the closest IEEE-754 float to the rational value.
#[inline]
fn clean_step_reciprocal(step: f64) -> Option<f64> {
    if step > 0.0 && step < 1.0 && step.is_finite() {
        let inv = (1.0 / step).round();
        if inv >= 1.0 && inv <= 1e15 && (inv * step - 1.0).abs() <= 4.0 * f64::EPSILON {
            return Some(inv);
        }
    }
    None
}

/// Find the smallest power-of-10 scale `10^p` (`p in 0..=12`) where both `base * 10^p` and
/// `step * 10^p` are integers within ULP tolerance (e.g. `base=0.05, step=0.03` -> `100.0`).
#[inline]
fn common_decimal_scale(base: f64, step: f64) -> Option<f64> {
    if !base.is_finite() || !step.is_finite() || step <= 0.0 {
        return None;
    }
    let mut scale = 1.0_f64;
    for _ in 0..=12 {
        let sb = base * scale;
        let ss = step * scale;
        if sb.abs() > 1e15 || ss.abs() > 1e15 {
            break;
        }
        let rb = sb.round();
        let rs = ss.round();
        if rs >= 1.0
            && (sb - rb).abs() <= 8.0 * f64::EPSILON * rb.abs().max(1.0)
            && (ss - rs).abs() <= 8.0 * f64::EPSILON * rs.abs().max(1.0)
        {
            return Some(scale);
        }
        scale *= 10.0;
    }
    None
}

/// Reconstruct `steps * step` onto the exact decimal/rational grid.
#[inline]
pub fn mul_step(steps: f64, step: f64) -> f64 {
    if steps == 0.0 {
        return 0.0;
    }
    if let Some(inv) = clean_step_reciprocal(step) {
        return steps / inv;
    }
    if let Some(scale) = common_decimal_scale(0.0, step) {
        let s_int = (step * scale).round();
        if (steps * s_int).abs() <= 9e15 {
            return (steps * s_int) / scale;
        }
    }
    steps * step
}

/// Reconstruct `base + steps * step` onto the exact decimal/rational grid without integer snapping.
#[inline]
pub fn snap_grid_value(base: f64, steps: f64, step: f64) -> f64 {
    if steps == 0.0 {
        return base;
    }
    if let Some(scale) = common_decimal_scale(base, step) {
        let b_int = (base * scale).round();
        let s_int = (step * scale).round();
        let total = b_int + steps * s_int;
        if total.abs() <= 9e15 {
            return total / scale;
        }
    }
    if let Some(inv) = clean_step_reciprocal(step) {
        let b_scaled = base * inv;
        let b_int = b_scaled.round();
        if (b_scaled - b_int).abs() <= 8.0 * f64::EPSILON * b_int.abs().max(1.0) {
            let total = b_int + steps;
            if total.abs() <= 9e15 {
                return total / inv;
            }
        }
    }
    base + steps * step
}

/// Effective atomic lot step for corporate-action split quantization.
/// - Fractional lot instruments (`qty_step < 1.0`, e.g. CFD 0.01 lots, Crypto 0.001): `spec.qty_step`.
/// - Odd-lot equity markets (`odd_lot_sell_all`, e.g. CN/HK board lots 100/400): `1.0` whole share.
/// - Other integer-step instruments: `spec.qty_step` (fallback `min_qty` or `1.0`).
#[inline]
pub fn split_qty_step(spec: &InstrumentSpecRs) -> f64 {
    if spec.qty_step > 0.0 && spec.qty_step < 1.0 {
        spec.qty_step
    } else if spec.odd_lot_sell_all {
        1.0
    } else if spec.qty_step > 0.0 {
        spec.qty_step
    } else if spec.min_qty > 0.0 {
        spec.min_qty
    } else {
        1.0
    }
}

/// Safe non-negative step floor `floor_safe(val / step) * step`.
#[inline]
pub fn floor_to_step(val: f64, step: f64) -> f64 {
    if !val.is_finite() || val <= 0.0 {
        return 0.0;
    }
    if !step.is_finite() || step <= 0.0 {
        return val;
    }
    let scaled = val / step;
    let steps = safe_floor_steps(scaled, scaled).max(0.0);
    mul_step(steps, step)
}

/// Exact tick rounding matching `rules.py:round_to_tick` via `f64::round_ties_even()` and
/// magnitude-scaled ULP-safe floor/ceil.
#[inline]
pub fn round_to_tick(price: f64, tick: f64, mode: TickRoundMode) -> f64 {
    if tick <= 0.0 || !price.is_finite() {
        return price;
    }
    let scaled = price / tick;
    let steps = match mode {
        TickRoundMode::Ceil => safe_ceil_steps(scaled, scaled),
        TickRoundMode::Floor => safe_floor_steps(scaled, scaled),
        TickRoundMode::Nearest => scaled.round_ties_even(),
    };
    mul_step(steps, tick)
}

// ── Table-driven minimum price step lookup (single source of truth in Market) ─

fn lookup_tick_schedule(
    schedule: &[TickSchedulePhaseRs],
    price: f64,
    day_ord: i32,
) -> Option<f64> {
    let p = round_9(price);
    for phase in schedule {
        let after_start = phase.start_ord.map_or(true, |s| day_ord >= s);
        let before_end = phase.end_ord.map_or(true, |e| day_ord <= e);
        if after_start && before_end {
            if phase.bands.is_empty() {
                continue;
            }
            for band in &phase.bands {
                let in_band = match band.up_to {
                    None => true,
                    Some(bound) => {
                        if phase.inclusive_upper {
                            p <= bound
                        } else {
                            p < bound
                        }
                    }
                };
                if in_band {
                    return Some(band.increment);
                }
            }
            return phase.bands.last().map(|b| b.increment);
        }
    }
    None
}

/// Allowed position modes per market rule (design.md Topic 2.4).
pub fn allowed_position_modes(market: MarketKind) -> &'static [PositionMode] {
    match market {
        MarketKind::Cn
        | MarketKind::Us
        | MarketKind::Hk
        | MarketKind::Tw
        | MarketKind::CryptoSpot
        | MarketKind::Fx => &[PositionMode::Net],
        MarketKind::CryptoPerp => &[PositionMode::Net, PositionMode::DualSide],
        MarketKind::Mt5Cfd => &[PositionMode::Net, PositionMode::Ticket],
    }
}

pub fn validate_position_mode(market: MarketKind, mode: PositionMode) -> Result<(), String> {
    if allowed_position_modes(market).contains(&mode) {
        Ok(())
    } else {
        let allowed: Vec<&str> = allowed_position_modes(market)
            .iter()
            .map(|m| m.as_str())
            .collect();
        Err(format!(
            "Market '{}' does not support positionMode='{}'; allowed modes: {:?}",
            market.as_str(),
            mode.as_str(),
            allowed
        ))
    }
}

/// Settlement resale restriction driven by Market's `settlement.sellAfterTradingDays`.
#[inline]
pub fn is_t_plus_1(spec: &InstrumentSpecRs) -> bool {
    spec.sell_after_trading_days > 0
}

#[inline]
pub fn strict_quote_currency(market: MarketKind) -> bool {
    matches!(market, MarketKind::Fx)
}

#[inline]
pub fn supports_funding(market: MarketKind) -> bool {
    matches!(market, MarketKind::CryptoPerp)
}

#[inline]
pub fn has_stock_margin_close_hook(market: MarketKind) -> bool {
    matches!(
        market,
        MarketKind::Cn | MarketKind::Us | MarketKind::Hk | MarketKind::Tw
    )
}

pub fn capital_model_for(spec: &InstrumentSpecRs, shorting_allowed: bool) -> CapitalModel {
    match spec.market {
        MarketKind::Cn | MarketKind::Us | MarketKind::Hk | MarketKind::Tw => {
            if shorting_allowed || spec.leverage > 1.0 {
                CapitalModel::StockMargin
            } else {
                CapitalModel::Cash
            }
        }
        MarketKind::CryptoSpot => {
            if shorting_allowed || spec.leverage > 1.0 {
                CapitalModel::MarginWallet
            } else {
                CapitalModel::Cash
            }
        }
        MarketKind::CryptoPerp | MarketKind::Fx | MarketKind::Mt5Cfd => CapitalModel::MarginWallet,
    }
}

pub fn tick_size(spec: &InstrumentSpecRs, price: f64, day_ord: i32) -> f64 {
    if !spec.tick_schedule.is_empty() {
        if let Some(step) = lookup_tick_schedule(&spec.tick_schedule, price, day_ord) {
            if step > 0.0 {
                return step;
            }
        }
    }
    if spec.price_tick > 0.0 {
        spec.price_tick
    } else {
        0.01
    }
}

/// Floor `raw_qty` to valid lot size (matching `rules.py:round_qty` + `MT5CfdRules.round_qty`).
pub fn round_qty(
    spec: &InstrumentSpecRs,
    raw_qty: f64,
    is_full_close: bool,
    current_pos_qty: f64,
    side: OrderSide,
) -> (f64, Option<&'static str>) {
    if !raw_qty.is_finite() || raw_qty <= 0.0 {
        return (0.0, Some("non_positive_qty"));
    }
    let abs_pos = current_pos_qty.abs();
    let is_closing_side = abs_pos > 0.0
        && ((current_pos_qty > 0.0 && side == OrderSide::Sell)
            || (current_pos_qty < 0.0 && side == OrderSide::Buy));
    let matches_full_pos =
        is_closing_side && (raw_qty - abs_pos).abs() <= 1e-9 * abs_pos.max(1e-15);

    // Full-close / exact-remaining exemption across ALL 7 markets (plus CN/HK odd-lot sell-all):
    // never reject residual dust below min_lot or off-step stub when closing the exact remaining position.
    if matches_full_pos && (is_full_close || spec.odd_lot_sell_all) {
        return (abs_pos, None);
    }
    let exceeds_mt5_volume_max = spec.market == MarketKind::Mt5Cfd
        && spec.volume_max > 0.0
        && !is_full_close
        && raw_qty > spec.volume_max + rel_tol(spec.volume_max);
    if matches_full_pos && !exceeds_mt5_volume_max {
        return (abs_pos, None);
    }

    let min_q = if spec.min_qty > 0.0 {
        spec.min_qty
    } else {
        1.0
    };
    let step = if spec.qty_step > 0.0 {
        spec.qty_step
    } else {
        min_q
    };
    if raw_qty < min_q - rel_tol(min_q) {
        return (0.0, Some("below_min_lot"));
    }
    let steps = safe_floor_steps((raw_qty - min_q) / step, raw_qty / step).max(0.0);
    let mut rounded = snap_grid_value(min_q, steps, step);
    if rounded < min_q - rel_tol(min_q) {
        return (0.0, Some("below_min_lot"));
    }

    if spec.market == MarketKind::Mt5Cfd
        && rounded > 0.0
        && spec.volume_max > 0.0
        && rounded > spec.volume_max + rel_tol(spec.volume_max)
        && !is_full_close
    {
        if spec.volume_max < min_q - rel_tol(min_q) {
            return (0.0, Some("above_volume_max"));
        }
        let max_steps = safe_floor_steps((spec.volume_max - min_q) / step, spec.volume_max / step);
        if max_steps < 0.0 {
            return (0.0, Some("above_volume_max"));
        }
        rounded = snap_grid_value(min_q, max_steps, step);
        if rounded < min_q - rel_tol(min_q) {
            return (0.0, Some("above_volume_max"));
        }
    }
    (rounded, None)
}

/// Compute `(exec_price, spread_cost, impact_cost)` for OHLC / Trade-tick fills.
///
/// When `is_real_quote` is true, `base_price` is ALREADY the exact live `ask` (Buy) or `bid` (Sell),
/// so fixed `half_spread_abs` / `half_spread_bps` / `cfd_spread_points` are NEVER double-charged!
#[allow(clippy::too_many_arguments)]
pub fn execution_price(
    spec: &InstrumentSpecRs,
    side: OrderSide,
    base_price: f64,
    qty: f64,
    impact_vol: f64,
    impact_adv: f64,
    is_maker: bool,
    cost_multiple: f64,
    is_real_quote: bool,
) -> (f64, f64, f64) {
    if is_real_quote {
        // Real Bid/Ask quotes already embody the live dynamic spread (zero double-charging!).
        if is_maker || cost_multiple <= 0.0 {
            return (base_price, 0.0, 0.0);
        }
        let slip_frac = (spec.slippage_bps * cost_multiple) / 10_000.0;
        let notional = qty.abs() * spec.contract_multiplier * base_price;
        let mut impact_frac = 0.0;
        if spec.impact_coeff > 0.0 && impact_adv > 0.0 && impact_vol > 0.0 && notional > 0.0 {
            impact_frac =
                spec.impact_coeff * impact_vol * (notional / impact_adv).sqrt() * cost_multiple;
        }
        let total_frac = slip_frac + impact_frac;
        if total_frac == 0.0 {
            return (base_price, 0.0, 0.0);
        }
        let exec_px = match side {
            OrderSide::Buy => base_price * (1.0 + total_frac),
            OrderSide::Sell => base_price * (1.0 - total_frac),
        };
        return (exec_px, notional * slip_frac, notional * impact_frac);
    }

    match spec.market {
        MarketKind::Fx => {
            let abs_half = if spec.half_spread_abs > 0.0 {
                spec.half_spread_abs * cost_multiple
            } else {
                0.0
            };
            let bps_rate = (if is_maker {
                spec.half_spread_bps
            } else {
                spec.half_spread_bps + spec.slippage_bps
            }) * cost_multiple;
            let bps_half = if bps_rate > 0.0 {
                base_price * (bps_rate / 10_000.0)
            } else {
                0.0
            };
            let spread_shift = abs_half + bps_half;
            let notional = qty.abs() * spec.contract_multiplier * base_price;
            let mut impact_frac = 0.0;
            if !is_maker
                && spec.impact_coeff > 0.0
                && cost_multiple > 0.0
                && impact_adv > 0.0
                && impact_vol > 0.0
                && notional > 0.0
            {
                impact_frac =
                    spec.impact_coeff * impact_vol * (notional / impact_adv).sqrt() * cost_multiple;
            }
            let impact_shift = base_price * impact_frac;
            let total_shift = spread_shift + impact_shift;
            let exec_px = match side {
                OrderSide::Buy => base_price + total_shift,
                OrderSide::Sell => base_price - total_shift,
            };
            let spread_cost = qty.abs() * spec.contract_multiplier * spread_shift;
            let impact_cost = notional * impact_frac;
            (exec_px, spread_cost, impact_cost)
        }
        MarketKind::Mt5Cfd => {
            // Honor explicit `half_spread_abs >= 0.0` (including explicit `0.0` override).
            // Fall back to `cfd_spread_points` only when `half_spread_abs` is unset (NaN or < 0.0).
            let full_spread = (if spec.half_spread_abs.is_finite() && spec.half_spread_abs >= 0.0 {
                spec.half_spread_abs * 2.0
            } else if spec.cfd_spread_points > 0.0 {
                let pt = if spec.cfd_point > 0.0 {
                    spec.cfd_point
                } else {
                    spec.price_tick
                };
                spec.cfd_spread_points * pt
            } else {
                0.0
            }) * cost_multiple;
            let bps_rate = (if is_maker {
                spec.half_spread_bps
            } else {
                spec.half_spread_bps + spec.slippage_bps
            }) * cost_multiple;
            let bps_shift = if bps_rate > 0.0 {
                base_price * (bps_rate / 10_000.0)
            } else {
                0.0
            };
            let spread_shift = if spec.cfd_chart_mode == "bid" && full_spread > 0.0 {
                (if side == OrderSide::Buy {
                    full_spread
                } else {
                    0.0
                }) + bps_shift
            } else {
                0.5 * full_spread + bps_shift
            };
            let notional = qty.abs() * spec.contract_multiplier * base_price;
            let mut impact_frac = 0.0;
            if !is_maker
                && spec.impact_coeff > 0.0
                && cost_multiple > 0.0
                && impact_adv > 0.0
                && impact_vol > 0.0
                && notional > 0.0
            {
                impact_frac =
                    spec.impact_coeff * impact_vol * (notional / impact_adv).sqrt() * cost_multiple;
            }
            let impact_shift = base_price * impact_frac;
            let total_shift = spread_shift + impact_shift;
            let exec_px = match side {
                OrderSide::Buy => base_price + total_shift,
                OrderSide::Sell => base_price - total_shift,
            };
            let spread_cost = qty.abs() * spec.contract_multiplier * spread_shift;
            let impact_cost = notional * impact_frac;
            (exec_px, spread_cost, impact_cost)
        }
        _ => {
            if is_maker {
                return (base_price, 0.0, 0.0);
            }
            let half_bps = (spec.half_spread_bps + spec.slippage_bps) * cost_multiple;
            let has_impact = spec.impact_coeff > 0.0 && impact_adv > 0.0 && cost_multiple > 0.0;
            if half_bps == 0.0 && !has_impact {
                return (base_price, 0.0, 0.0);
            }
            let notional = qty.abs() * spec.contract_multiplier * base_price;
            let spread_frac = half_bps / 10_000.0;
            let mut impact_frac = 0.0;
            if has_impact && impact_vol > 0.0 && notional > 0.0 {
                impact_frac =
                    spec.impact_coeff * impact_vol * (notional / impact_adv).sqrt() * cost_multiple;
            }
            let total_frac = spread_frac + impact_frac;
            let exec_px = match side {
                OrderSide::Buy => base_price * (1.0 + total_frac),
                OrderSide::Sell => base_price * (1.0 - total_frac),
            };
            (exec_px, notional * spread_frac, notional * impact_frac)
        }
    }
}

fn lookup_tax_rate(schedule: &[TaxScheduleRow], day_ord: i32, side: OrderSide) -> f64 {
    for row in schedule {
        if row.start_ord <= day_ord && row.end_ord.map_or(true, |e| day_ord <= e) {
            return match side {
                OrderSide::Buy => row.buy_rate,
                OrderSide::Sell => row.sell_rate,
            };
        }
    }
    0.0
}

pub fn tax_rounding(spec: &InstrumentSpecRs, day_ord: i32) -> Option<f64> {
    if !spec.stamp_duty_enabled {
        return None;
    }
    if !spec.tax_schedule.is_empty() {
        for row in &spec.tax_schedule {
            if row.start_ord <= day_ord && row.end_ord.map_or(true, |e| day_ord <= e) {
                if row.has_rounding {
                    return row.rounding_unit;
                }
                return spec.tax_rounding;
            }
        }
        return None;
    }
    spec.tax_rounding
}

fn compute_schedule_tax(
    spec: &InstrumentSpecRs,
    side: OrderSide,
    day_ord: i32,
    tax_notional: f64,
    cost_multiple: f64,
) -> f64 {
    if !spec.stamp_duty_enabled || spec.tax_schedule.is_empty() {
        return 0.0;
    }
    let rate = lookup_tax_rate(&spec.tax_schedule, day_ord, side);
    if rate <= 0.0 {
        return 0.0;
    }
    let raw_tax = tax_notional * rate;
    if let Some(unit) = tax_rounding(spec, day_ord) {
        if unit > 0.0 {
            let scaled = raw_tax / unit;
            return mul_step(safe_ceil_steps(scaled, scaled), unit) * cost_multiple;
        }
    }
    raw_tax * cost_multiple
}

/// Exact commission and tax calculation for all 7 markets (same trade & tax currency).
pub fn commission_and_tax(
    spec: &InstrumentSpecRs,
    side: OrderSide,
    qty: f64,
    exec_price: f64,
    day_ord: i32,
    is_maker: bool,
    cost_multiple: f64,
) -> (f64, f64) {
    commission_and_tax_with_fx(
        spec,
        side,
        qty,
        exec_price,
        day_ord,
        is_maker,
        cost_multiple,
        1.0,
        1.0,
    )
}

/// Exact commission (in trade currency) and tax (in tax currency) for all 7 markets.
///
/// When trade currency differs from tax currency (e.g. HK USD/CNY dual-counter ETF with HKD stamp
/// duty), converts trade notional into tax currency via `fx_rate / tax_fx_rate` BEFORE computing
/// stamp duty and rounding up to `tax_rounding` (1 HKD).
#[allow(clippy::too_many_arguments)]
pub fn commission_and_tax_with_fx(
    spec: &InstrumentSpecRs,
    side: OrderSide,
    qty: f64,
    exec_price: f64,
    day_ord: i32,
    is_maker: bool,
    cost_multiple: f64,
    fx_rate: f64,
    tax_fx_rate: f64,
) -> (f64, f64) {
    let notional = qty.abs() * spec.contract_multiplier * exec_price;
    let tax_fx_ratio = if fx_rate.is_finite()
        && fx_rate > 0.0
        && tax_fx_rate.is_finite()
        && tax_fx_rate > 0.0
    {
        fx_rate / tax_fx_rate
    } else {
        1.0
    };
    let tax_notional = notional * tax_fx_ratio;
    match spec.market {
        MarketKind::Cn | MarketKind::Hk | MarketKind::Tw => {
            if notional <= 0.0 {
                return (0.0, 0.0);
            }
            let fee = if spec.commission_rate > 0.0 || spec.commission_min > 0.0 {
                spec.commission_min.max(notional * spec.commission_rate) * cost_multiple
            } else {
                0.0
            };
            let tax = compute_schedule_tax(spec, side, day_ord, tax_notional, cost_multiple);
            (fee, tax)
        }
        MarketKind::Us => {
            if notional <= 0.0 {
                return (0.0, 0.0);
            }
            let mut fee = if spec.commission_rate > 0.0 {
                spec.commission_min.max(notional * spec.commission_rate)
            } else if spec.commission_per_share > 0.0 || spec.commission_min > 0.0 {
                spec.commission_min
                    .max(qty.abs() * spec.commission_per_share)
            } else {
                0.0
            };
            if fee > 0.0 {
                if let Some(max_rate) = spec.commission_max_rate {
                    if max_rate > 0.0 {
                        fee = fee.min(notional * max_rate);
                    }
                }
            }
            let tax = compute_schedule_tax(spec, side, day_ord, tax_notional, cost_multiple);
            (fee * cost_multiple, tax)
        }
        MarketKind::CryptoSpot | MarketKind::CryptoPerp => {
            let rate = if is_maker {
                spec.maker_fee
            } else {
                spec.taker_fee
            };
            (notional * rate * cost_multiple, 0.0)
        }
        MarketKind::Fx => {
            if spec.commission_rate <= 0.0 && spec.commission_min <= 0.0 {
                return (0.0, 0.0);
            }
            let fee = spec.commission_min.max(notional * spec.commission_rate) * cost_multiple;
            (fee, 0.0)
        }
        MarketKind::Mt5Cfd => {
            let mut fee = 0.0;
            if spec.commission_per_lot > 0.0 {
                fee += qty.abs() * spec.commission_per_lot * cost_multiple;
            }
            if spec.commission_rate > 0.0 || spec.commission_min > 0.0 {
                fee += spec.commission_min.max(notional * spec.commission_rate) * cost_multiple;
            }
            (fee, 0.0)
        }
    }
}

/// Exact MT5 CFD overnight rollover swap across ALL 9 `ENUM_SYMBOL_SWAP_MODE` values (0..8)
/// and ALL 5 deposit-currency FX conversion branches (mode 4) + 3-way `tickValueCurrency` check (mode 1).
#[allow(clippy::too_many_arguments)]
pub fn compute_mt5_swap_cash_delta(
    spec: &InstrumentSpecRs,
    qty: f64,
    current_price: f64,
    avg_entry_price: f64,
    rollover_days: i32,
    fx_rate: f64,
    account_currency: &str,
    margin_fx_rate: Option<f64>,
    deposit_fx_rate: Option<f64>,
) -> f64 {
    let mode = spec.cfd_swap_mode;
    if mode == 0 || qty == 0.0 || rollover_days <= 0 {
        return 0.0;
    }
    let rate = if qty > 0.0 {
        spec.cfd_swap_long
    } else {
        spec.cfd_swap_short
    };
    if rate == 0.0 {
        return 0.0;
    }
    let lots = qty.abs();
    let days_f = rollover_days as f64;
    let point = if spec.cfd_point > 0.0 {
        spec.cfd_point
    } else {
        spec.price_tick
    };
    let mult = spec.contract_multiplier;
    let tv_ccy = norm_ccy(&spec.cfd_tick_value_currency);
    let profit_ccy = norm_ccy(&spec.currency);
    let acct_ccy = norm_ccy(account_currency);

    match mode {
        1 => {
            // SYMBOL_SWAP_MODE_POINTS
            if spec.cfd_tick_value > 0.0 && spec.price_tick > 0.0 {
                let val_per_pt = spec.cfd_tick_value * (point / spec.price_tick);
                if !tv_ccy.is_empty() && !acct_ccy.is_empty() && tv_ccy == acct_ccy {
                    return rate * val_per_pt * lots * days_f;
                }
                if tv_ccy.is_empty() || (!profit_ccy.is_empty() && tv_ccy == profit_ccy) {
                    return rate * val_per_pt * lots * days_f * fx_rate;
                }
                // Third-currency tickValue falls through to contract-size value-per-point in profit currency.
            }
            let val_per_pt = point * mult;
            rate * val_per_pt * lots * days_f * fx_rate
        }
        2 => {
            // SYMBOL_SWAP_MODE_CURRENCY_SYMBOL (swap denominated in symbol's base currency)
            let base_ccy = norm_ccy(&spec.cfd_currency_base);
            let conv_fx = if base_ccy.is_empty() {
                fx_rate
            } else if !acct_ccy.is_empty() && base_ccy == acct_ccy {
                1.0
            } else if !profit_ccy.is_empty() && base_ccy == profit_ccy {
                fx_rate
            } else if current_price.is_finite() && current_price > 0.0 {
                // Direct FX pair semantics (base != profit and base != account): 1 base = current_price * fx_rate acct
                current_price * fx_rate
            } else {
                fx_rate
            };
            rate * lots * days_f * conv_fx
        }
        3 => {
            // SYMBOL_SWAP_MODE_CURRENCY_MARGIN
            let m_fx = margin_fx_rate.unwrap_or(fx_rate);
            rate * lots * days_f * m_fx
        }
        4 => {
            // SYMBOL_SWAP_MODE_CURRENCY_DEPOSIT (all 5 branches)
            let mut dep_fx = 1.0;
            if !tv_ccy.is_empty() && !acct_ccy.is_empty() && tv_ccy != acct_ccy {
                if let Some(explicit_dep) = deposit_fx_rate {
                    dep_fx = explicit_dep;
                } else if !profit_ccy.is_empty() && tv_ccy == profit_ccy {
                    dep_fx = fx_rate;
                } else if let Some(mfx) = margin_fx_rate.filter(|_| {
                    !spec.cfd_currency_margin.is_empty()
                        && tv_ccy == norm_ccy(&spec.cfd_currency_margin)
                }) {
                    dep_fx = mfx;
                } else if !spec.cfd_currency_base.is_empty()
                    && !profit_ccy.is_empty()
                    && tv_ccy == norm_ccy(&spec.cfd_currency_base)
                    && norm_ccy(&spec.cfd_currency_base) != profit_ccy
                    && current_price.is_finite()
                    && current_price > 0.0
                {
                    dep_fx = current_price * fx_rate;
                } else if spec.cfd_tick_value > 0.0 && spec.price_tick > 0.0 && mult > 0.0 {
                    dep_fx = ((spec.price_tick * mult) / spec.cfd_tick_value) * fx_rate;
                }
            }
            rate * lots * days_f * dep_fx
        }
        5 | 7 | 8 => {
            // INTEREST_CURRENT, REOPEN_CURRENT, REOPEN_BID
            let notional = lots * mult * current_price;
            (rate / 100.0) * notional * (days_f / 360.0) * fx_rate
        }
        6 => {
            // SYMBOL_SWAP_MODE_INTEREST_OPEN
            let ref_px = if avg_entry_price > 0.0 {
                avg_entry_price
            } else {
                current_price
            };
            let notional = lots * mult * ref_px;
            (rate / 100.0) * notional * (days_f / 360.0) * fx_rate
        }
        _ => 0.0,
    }
}

/// Count MT5 rollover days across `(prev_session_id, curr_session_id]` with triple-swap day.
pub fn count_mt5_rollover_days(prev_session_id: i32, curr_session_id: i32, triple_mt5_dow: i32) -> i32 {
    if prev_session_id <= 0 || curr_session_id <= prev_session_id {
        return 0;
    }
    let triple = triple_mt5_dow.rem_euclid(7);
    let mut rollover_days = 0;
    for ord_day in prev_session_id..curr_session_id {
        let mt5_dow = mt5_dow_from_ordinal(ord_day);
        if mt5_dow == 0 || mt5_dow == 6 {
            continue;
        }
        rollover_days += if mt5_dow == triple { 3 } else { 1 };
    }
    rollover_days
}

/// Per-position initial margin for a given `qty`, `price`, `fx_rate`, `margin_fx_rate`.
pub fn position_initial_margin_amount(
    spec: &InstrumentSpecRs,
    cm: CapitalModel,
    abs_qty: f64,
    price: f64,
    fx_rate: f64,
    margin_fx_rate: f64,
) -> f64 {
    if abs_qty <= 0.0 || cm == CapitalModel::Cash {
        return 0.0;
    }
    if spec.market == MarketKind::Mt5Cfd {
        if spec.cfd_margin_initial > 0.0 {
            return abs_qty * spec.cfd_margin_initial * margin_fx_rate;
        }
        if spec.cfd_margin_rate > 0.0 {
            return abs_qty * spec.contract_multiplier * price * fx_rate * spec.cfd_margin_rate;
        }
    }
    let lev = spec.leverage.max(1.0);
    abs_qty * spec.contract_multiplier * price * fx_rate / lev
}

/// Per-position maintenance margin for a given signed `qty`, `price`, `fx_rate`, `margin_fx_rate`.
pub fn position_maintenance_margin_amount(
    spec: &InstrumentSpecRs,
    cm: CapitalModel,
    signed_qty: f64,
    price: f64,
    fx_rate: f64,
    margin_fx_rate: f64,
) -> f64 {
    if signed_qty == 0.0 || cm == CapitalModel::Cash {
        return 0.0;
    }
    let abs_qty = signed_qty.abs();
    match cm {
        CapitalModel::Cash => 0.0,
        CapitalModel::StockMargin => {
            let mv = abs_qty * spec.contract_multiplier * price * fx_rate;
            let rate = if signed_qty > 0.0 {
                spec.maintenance_margin_rate
            } else {
                spec.short_maintenance_rate
            };
            mv * rate
        }
        CapitalModel::MarginWallet => {
            if spec.market == MarketKind::Mt5Cfd && spec.cfd_margin_maintenance > 0.0 {
                return abs_qty * spec.cfd_margin_maintenance * margin_fx_rate;
            }
            abs_qty * spec.contract_multiplier * price * fx_rate * spec.maintenance_margin_rate
        }
    }
}

/// MT5 CFD hedged-leg initial margin per official MQL5 `SYMBOL_MARGIN_HEDGED` semantics:
/// - When `cfd_margin_initial > 0`: `cfd_margin_hedged` is a fixed currency amount per hedged lot (converted via `margin_fx_rate`).
/// - When `cfd_margin_initial == 0`: `cfd_margin_hedged` is the hedged contract size per lot (e.g. 50 oz for 100-oz Gold = 50% margin),
///   converted via `price * fx_rate * cfd_margin_rate` (or `/ leverage`).
pub fn mt5_hedged_initial_margin_amount(
    spec: &InstrumentSpecRs,
    cm: CapitalModel,
    hedged_lots: f64,
    price: f64,
    fx_rate: f64,
    margin_fx_rate: f64,
) -> f64 {
    if hedged_lots <= 0.0 || spec.cfd_margin_hedged <= 0.0 || cm == CapitalModel::Cash {
        return 0.0;
    }
    if spec.cfd_margin_initial > 0.0 {
        return hedged_lots * spec.cfd_margin_hedged * margin_fx_rate;
    }
    if spec.cfd_margin_rate > 0.0 {
        return hedged_lots * spec.cfd_margin_hedged * price * fx_rate * spec.cfd_margin_rate;
    }
    let lev = spec.leverage.max(1.0);
    hedged_lots * spec.cfd_margin_hedged * price * fx_rate / lev
}

/// MT5 CFD hedged-leg maintenance margin matching `mt5_hedged_initial_margin_amount`.
pub fn mt5_hedged_maintenance_margin_amount(
    spec: &InstrumentSpecRs,
    cm: CapitalModel,
    hedged_lots: f64,
    price: f64,
    fx_rate: f64,
    margin_fx_rate: f64,
) -> f64 {
    if hedged_lots <= 0.0 || spec.cfd_margin_hedged <= 0.0 || cm == CapitalModel::Cash {
        return 0.0;
    }
    if spec.cfd_margin_initial > 0.0 {
        let ratio = if spec.cfd_margin_maintenance > 0.0 {
            (spec.cfd_margin_maintenance / spec.cfd_margin_initial).min(1.0)
        } else {
            (spec.maintenance_margin_rate * spec.leverage.max(1.0)).min(1.0)
        };
        return hedged_lots * spec.cfd_margin_hedged * ratio * margin_fx_rate;
    }
    if spec.cfd_margin_maintenance > 0.0 && spec.contract_multiplier > 0.0 {
        let scale = spec.cfd_margin_hedged / spec.contract_multiplier;
        return hedged_lots * scale * spec.cfd_margin_maintenance * margin_fx_rate;
    }
    hedged_lots * spec.cfd_margin_hedged * price * fx_rate * spec.maintenance_margin_rate
}

/// Check CN/TW daily limit-up/limit-down & halted `can_fill` gate.
#[allow(clippy::too_many_arguments)]
pub fn can_fill_bar(
    spec: &InstrumentSpecRs,
    side: OrderSide,
    is_delisting_exit: bool,
    valid: bool,
    raw_open: f64,
    raw_high: f64,
    raw_low: f64,
    raw_close: f64,
    raw_volume: f64,
    fill_px: f64,
    lower_limit: f64,
    upper_limit: f64,
    phase: u8,
) -> Result<(), &'static str> {
    if is_delisting_exit {
        return Ok(());
    }
    if !valid {
        return Err("halted");
    }
    if (phase == 3 || spec.volume_cap_pct.unwrap_or(0.0) > 0.0)
        && raw_volume.is_finite()
        && raw_volume <= 0.0
    {
        return Err("halted");
    }
    if matches!(spec.market, MarketKind::Cn | MarketKind::Tw) {
        let eps = 1e-9;
        if side == OrderSide::Sell && lower_limit.is_finite() {
            if (phase == 1 && raw_open <= lower_limit + eps)
                || (phase == 3 && raw_close <= lower_limit + eps)
                || (phase == 2 && (raw_high <= lower_limit + eps || fill_px <= lower_limit + eps))
                || fill_px <= lower_limit + eps
            {
                return Err("limit_down");
            }
        }
        if side == OrderSide::Buy && upper_limit.is_finite() {
            if (phase == 1 && raw_open >= upper_limit - eps)
                || (phase == 3 && raw_close >= upper_limit - eps)
                || (phase == 2 && (raw_low >= upper_limit - eps || fill_px >= upper_limit - eps))
                || fill_px >= upper_limit - eps
            {
                return Err("limit_up");
            }
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn mt5_swap_mode2_non_fx_cfd_never_multiplies_index_price() {
        // US500 CFD: base=USD, profit=USD, acct=USD, price=5000.0
        let mut us500 = InstrumentSpecRs::default();
        us500.market = MarketKind::Mt5Cfd;
        us500.currency = "USD".to_string();
        us500.cfd_currency_base = "USD".to_string();
        us500.cfd_currency_profit = "USD".to_string();
        us500.cfd_swap_mode = 2;
        us500.cfd_swap_long = -2.5;
        let sw_us = compute_mt5_swap_cash_delta(&us500, 1.0, 5000.0, 5000.0, 1, 1.0, "USD", None, None);
        assert!((sw_us - (-2.5)).abs() < 1e-12, "got {sw_us}");

        // DE40 CFD: base=EUR, profit=EUR, acct=USD, price=18000.0, fx_rate=1.10
        let mut de40 = us500.clone();
        de40.currency = "EUR".to_string();
        de40.cfd_currency_base = "EUR".to_string();
        de40.cfd_currency_profit = "EUR".to_string();
        let sw_de = compute_mt5_swap_cash_delta(&de40, 2.0, 18000.0, 18000.0, 1, 1.10, "USD", None, None);
        assert!((sw_de - (-5.5)).abs() < 1e-12, "got {sw_de}");

        // Empty base_ccy guard: never multiplies price
        let mut no_base = us500.clone();
        no_base.cfd_currency_base = String::new();
        let sw_nb = compute_mt5_swap_cash_delta(&no_base, 1.0, 5000.0, 5000.0, 1, 1.0, "USD", None, None);
        assert!((sw_nb - (-2.5)).abs() < 1e-12, "got {sw_nb}");

        // FX direct pair EURUSD: base=EUR, profit=USD, acct=USD, price=1.10, fx_rate=1.0
        let mut eurusd = us500.clone();
        eurusd.currency = "USD".to_string();
        eurusd.cfd_currency_base = "EUR".to_string();
        eurusd.cfd_currency_profit = "USD".to_string();
        let sw_fx = compute_mt5_swap_cash_delta(&eurusd, 1.0, 1.10, 1.10, 1, 1.0, "USD", None, None);
        assert!((sw_fx - (-2.75)).abs() < 1e-12, "got {sw_fx}");
    }
}
