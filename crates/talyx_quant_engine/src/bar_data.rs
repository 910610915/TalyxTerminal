//! Contiguous Rust bar-matrix storage & auxiliary streams (magnifier, multi-TF, timers).
use std::collections::HashMap;

use crate::types::{CorporateActionRs, FundingEventRs, InstrumentSpecRs};

/// Contiguous `(T, S)` row-major bar matrices loaded once from Python `MarketData`.
pub struct BarMatrixData {
    pub n_bars: usize,
    pub n_syms: usize,
    pub specs: Vec<InstrumentSpecRs>,
    pub open_times_ns: Vec<i64>,             // (T,)
    pub close_times_ns: Vec<i64>,            // (T,)
    pub known_times_ns: Vec<i64>,            // (T,)
    pub session_ids: Vec<i32>,               // (T * S)
    pub daily_day_ids: Vec<i32>,             // (T,)
    pub session_ends: Vec<bool>,             // (T,)
    pub sym_session_ends: Vec<bool>,         // (T * S)
    pub raw_open: Vec<f64>,                  // (T * S)
    pub raw_high: Vec<f64>,                  // (T * S)
    pub raw_low: Vec<f64>,                   // (T * S)
    pub raw_close: Vec<f64>,                 // (T * S)
    pub raw_volume: Vec<f64>,                // (T * S)
    pub valid: Vec<bool>,                    // (T * S)
    pub all_valid: bool,

    // Optional 2D arrays (T * S)
    pub mark_open: Option<Vec<f64>>,
    pub mark_high: Option<Vec<f64>>,
    pub mark_low: Option<Vec<f64>>,
    pub mark_close: Option<Vec<f64>>,
    pub index_open: Option<Vec<f64>>,
    pub index_high: Option<Vec<f64>>,
    pub index_low: Option<Vec<f64>>,
    pub index_close: Option<Vec<f64>>,
    pub lower_limit: Option<Vec<f64>>,
    pub upper_limit: Option<Vec<f64>>,
    pub impact_vol: Option<Vec<f64>>,
    pub impact_adv: Option<Vec<f64>>,
    pub bar_open_times_ns: Option<Vec<i64>>,
    pub bar_close_times_ns: Option<Vec<i64>>,
    pub fx_rates: Option<Vec<f64>>,
    pub tax_fx_rates: Option<Vec<f64>>,
    pub margin_fx_rates: Option<Vec<f64>>,
    pub membership: Option<Vec<bool>>,

    pub is_multi_calendar: bool,
    pub interest_days: HashMap<i32, i32>,
    pub corporate_actions: Vec<Vec<CorporateActionRs>>,
    pub funding_events: Vec<Vec<FundingEventRs>>,

    /// Optional low-timeframe magnifier bars per symbol (sorted by `open_time_ns`).
    pub magnifier_bars: Vec<Vec<SubBarRs>>,
}

#[derive(Clone, Copy, Debug)]
pub struct SubBarRs {
    pub open_time_ns: i64,
    pub close_time_ns: i64,
    pub open: f64,
    pub high: f64,
    pub low: f64,
    pub close: f64,
    pub volume: f64,
    pub mark_open: f64,
    pub mark_high: f64,
    pub mark_low: f64,
    pub mark_close: f64,
    pub index_open: f64,
    pub index_high: f64,
    pub index_low: f64,
    pub index_close: f64,
}

impl Default for SubBarRs {
    fn default() -> Self {
        Self {
            open_time_ns: 0,
            close_time_ns: 0,
            open: 0.0,
            high: 0.0,
            low: 0.0,
            close: 0.0,
            volume: 0.0,
            mark_open: f64::NAN,
            mark_high: f64::NAN,
            mark_low: f64::NAN,
            mark_close: f64::NAN,
            index_open: f64::NAN,
            index_high: f64::NAN,
            index_low: f64::NAN,
            index_close: f64::NAN,
        }
    }
}

impl BarMatrixData {
    #[inline]
    pub fn idx(&self, bar: usize, sym: usize) -> usize {
        bar * self.n_syms + sym
    }

    #[inline]
    pub fn is_valid(&self, bar: usize, sym: usize) -> bool {
        if self.all_valid {
            true
        } else {
            self.valid[bar * self.n_syms + sym]
        }
    }

    #[inline]
    pub fn bar_open_ns(&self, bar: usize, sym: usize) -> i64 {
        if let Some(ref arr) = self.bar_open_times_ns {
            arr[bar * self.n_syms + sym]
        } else {
            self.open_times_ns[bar]
        }
    }

    #[inline]
    pub fn session_id(&self, bar: usize, sym: usize) -> i32 {
        self.session_ids[bar * self.n_syms + sym]
    }

    #[inline]
    pub fn raw_open_at(&self, bar: usize, sym: usize) -> f64 {
        self.raw_open[bar * self.n_syms + sym]
    }

    #[inline]
    pub fn raw_high_at(&self, bar: usize, sym: usize) -> f64 {
        self.raw_high[bar * self.n_syms + sym]
    }

    #[inline]
    pub fn raw_low_at(&self, bar: usize, sym: usize) -> f64 {
        self.raw_low[bar * self.n_syms + sym]
    }

    #[inline]
    pub fn raw_close_at(&self, bar: usize, sym: usize) -> f64 {
        self.raw_close[bar * self.n_syms + sym]
    }

    #[inline]
    pub fn raw_volume_at(&self, bar: usize, sym: usize) -> f64 {
        self.raw_volume[bar * self.n_syms + sym]
    }

    #[inline]
    pub fn lower_limit_at(&self, bar: usize, sym: usize) -> f64 {
        self.lower_limit
            .as_ref()
            .map_or(f64::NAN, |v| v[bar * self.n_syms + sym])
    }

    #[inline]
    pub fn upper_limit_at(&self, bar: usize, sym: usize) -> f64 {
        self.upper_limit
            .as_ref()
            .map_or(f64::NAN, |v| v[bar * self.n_syms + sym])
    }

    #[inline]
    pub fn impact_vol_at(&self, bar: usize, sym: usize) -> f64 {
        self.impact_vol
            .as_ref()
            .map_or(0.0, |v| v[bar * self.n_syms + sym])
    }

    #[inline]
    pub fn impact_adv_at(&self, bar: usize, sym: usize) -> f64 {
        self.impact_adv
            .as_ref()
            .map_or(0.0, |v| v[bar * self.n_syms + sym])
    }

    #[inline]
    pub fn is_member(&self, visible_bar: i64, sym: usize) -> bool {
        match self.membership {
            None => true,
            Some(ref m) => visible_bar >= 0 && m[(visible_bar as usize) * self.n_syms + sym],
        }
    }

    /// Compute per-symbol session-end matrix matching `clock.py` lines 163–176.
    pub fn compute_sym_session_ends(
        n_bars: usize,
        n_syms: usize,
        valid: &[bool],
        session_ids: &[i32],
        session_ends: &[bool],
        is_multi_calendar: bool,
    ) -> Vec<bool> {
        let mut sym_se = vec![false; n_bars * n_syms];
        if n_bars == 0 || n_syms == 0 {
            return sym_se;
        }
        for s in 0..n_syms {
            let mut valid_idx: Vec<usize> = Vec::new();
            for t in 0..n_bars {
                if valid[t * n_syms + s] {
                    valid_idx.push(t);
                }
            }
            if !valid_idx.is_empty() {
                for k in 0..valid_idx.len() {
                    let t = valid_idx[k];
                    let is_end = if k + 1 < valid_idx.len() {
                        let t_next = valid_idx[k + 1];
                        session_ids[t_next * n_syms + s] != session_ids[t * n_syms + s]
                    } else {
                        true
                    };
                    if is_end {
                        sym_se[t * n_syms + s] = true;
                    }
                }
            } else if !is_multi_calendar {
                for t in 0..n_bars {
                    sym_se[t * n_syms + s] = session_ends[t];
                }
            }
        }
        sym_se
    }
}
