//! Full-tick (Quote / Trade) simulation loop with GIL-free scan windows, throttling,
//! multi-TF bar aggregation, timers, and implicit UTC day-roll lifecycle.
use std::collections::HashMap;

use crate::driver::aux_scheduler::AuxEventScheduler;
use crate::driver::snapshots::DailySnapshotRecorder;
use crate::driver::{flush_callbacks, CoreCell, StrategyHost};
use crate::engine::SimulationCore;
use crate::event_clock::{ParquetTickStream, ThrottleFilter};
use crate::streaming::AggregatedBar;
use crate::types::{TickRecord, CANCEL_CHECK_STRIDE, DAY_NS};

pub enum TickSource<'a> {
    Parquet(&'a mut ParquetTickStream),
    Slice(&'a [TickRecord]),
}

pub struct TickRunOutput {
    pub final_equity: f64,
    pub daily_times_ns: Vec<i64>,
    pub daily_session_ids: Vec<i32>,
    pub daily_equity_pts: Vec<f64>,
    pub gross_exposure: Vec<f64>,
    pub net_exposure: Vec<f64>,
    pub margin_used: Vec<f64>,
    pub maint_margin: Vec<f64>,
    pub cash_series: Vec<f64>,
    pub holdings_daily: Vec<f64>,
    pub subdaily_times_ns: Vec<i64>,
    pub subdaily_equity_pts: Vec<f64>,
    pub subdaily_bucket_ns: i64,
    pub cancelled: bool,
    pub lightweight: bool,
}

struct TickLoopState {
    throttle: ThrottleFilter,
    aux_sched: AuxEventScheduler,
    daily: DailySnapshotRecorder,
    bucket_ns: i64,
    next_bucket_ns: i64,
    subdaily_times: Vec<i64>,
    subdaily_equity: Vec<f64>,
    last_day_ord: i32,
    had_tick_in_run: bool,
    next_day_ns: i64,
    last_ts_ns: i64,
    next_cancel_check: usize,
    pure_time_throttle: bool,
    next_throttle_ns: i64,
    all_syms: Vec<usize>,
}

struct ScanStop {
    cb_rec: Option<TickRecord>,
    need_flush: bool,
    fired_timers: Vec<(u32, i64)>,
    closed_bars: Vec<(u16, AggregatedBar)>,
    cancelled: bool,
}

/// Implicit UTC day-roll lifecycle (when no explicit `session_boundaries` were supplied).
/// Runs Day 1 close accounting & daily snapshot stamped with Day 1's end/last timestamp BEFORE
/// Day 2 session-open accounting and BEFORE Day 2 timers or ticks execute.
fn maybe_implicit_utc_day_roll(
    core: &mut SimulationCore,
    state: &mut TickLoopState,
    n_syms: usize,
    is_warmup: bool,
    target_ts_ns: i64,
) -> Result<bool, String> {
    if target_ts_ns < state.next_day_ns {
        return Ok(false);
    }
    let mut produced_cb = false;
    let day_ord = (target_ts_ns.div_euclid(DAY_NS) + 719_163) as i32;
    if state.last_day_ord >= 0 && day_ord > state.last_day_ord {
        if is_warmup {
            for s in 0..n_syms {
                core.prev_session_id[s] = day_ord;
            }
        } else if !state.aux_sched.has_explicit_session_close {
            let cal_days = (day_ord - state.last_day_ord).max(1);
            let mut id_map = HashMap::with_capacity(n_syms);
            for &s in &state.all_syms {
                id_map.insert(s, cal_days);
            }
            let day1_utc_end = ((state.last_day_ord as i64 - 719_163 + 1).saturating_mul(DAY_NS))
                .saturating_sub(1);
            let day1_close_ns = if state.last_ts_ns > 0 && state.last_ts_ns <= day1_utc_end {
                state.last_ts_ns
            } else {
                day1_utc_end
            };
            let day2_open_ns = (day_ord as i64 - 719_163).saturating_mul(DAY_NS);
            let saved_ns = core.event_ns;
            core.event_ns = day1_close_ns;
            core.on_session_close_accounting(
                None,
                core.current_bar,
                day1_close_ns,
                state.last_day_ord,
                &state.all_syms,
                Some(&id_map),
            )?;
            if state.had_tick_in_run {
                state
                    .daily
                    .record_tick_day(core, day1_close_ns, state.last_day_ord);
            }
            core.event_ns = day2_open_ns;
            for &s in &state.all_syms {
                core.apply_session_open_tick(s, day2_open_ns, day_ord)?;
            }
            core.event_ns = saved_ns;
            if !core.pending_callbacks.is_empty() {
                produced_cb = true;
            }
        }
    } else if state.last_day_ord < 0 {
        for s in 0..n_syms {
            if core.prev_session_id[s] == -1 {
                core.prev_session_id[s] = day_ord;
            }
        }
    }
    state.last_day_ord = day_ord;
    state.next_day_ns = (target_ts_ns.div_euclid(DAY_NS) + 1).saturating_mul(DAY_NS);
    Ok(produced_cb)
}

#[allow(clippy::too_many_arguments)]
fn scan_tick_chunk(
    core: &mut SimulationCore,
    chunk: &[TickRecord],
    i: &mut usize,
    state: &mut TickLoopState,
    n_syms: usize,
    throttle_ns: i64,
    has_on_tick: bool,
    has_on_trade: bool,
    has_on_timer: bool,
    has_bar_aggs: bool,
    record_history: bool,
) -> Result<ScanStop, String> {
    let len = chunk.len();
    let mut cb_rec: Option<TickRecord> = None;
    let mut need_flush = false;
    let mut fired_timers: Vec<(u32, i64)> = Vec::new();
    let mut closed_bars: Vec<(u16, AggregatedBar)> = Vec::new();
    let mut cancelled = false;
    let is_warmup = core.warmup_mode;

    while *i < len {
        if *i >= state.next_cancel_check {
            if core.cancel_flag.is_cancelled() {
                cancelled = true;
                break;
            }
            state.next_cancel_check = (*i).saturating_add(CANCEL_CHECK_STRIDE as usize);
        }
        let rec = unsafe { *chunk.get_unchecked(*i) };

        // 0. Fire strictly causal timers with `fire_ns <= rec.ts_ns` BEFORE updating quotes to `rec`
        //    (eliminating lookahead of `rec`'s bid/ask/trade price inside `on_timer`), and AFTER
        //    completing any implicit Day 1 -> Day 2 roll due at `min_fire`!
        if !is_warmup && has_on_timer && !core.timers.is_empty() {
            let mut min_fire = i64::MAX;
            for t in &core.timers {
                if t.2 <= rec.ts_ns && t.2 < min_fire {
                    min_fire = t.2;
                }
            }
            if min_fire <= rec.ts_ns {
                let mut aux_cb = false;
                if min_fire >= state.aux_sched.next_ts() {
                    let max_prio = if min_fire < rec.ts_ns { u16::MAX } else { 1 };
                    if state
                        .aux_sched
                        .drain_due(core, min_fire, max_prio, &mut state.daily)?
                    {
                        aux_cb = true;
                    }
                }
                if maybe_implicit_utc_day_roll(core, state, n_syms, is_warmup, min_fire)? {
                    aux_cb = true;
                }
                if !core.ledger.bankrupt {
                    for t in &mut core.timers {
                        if t.2 == min_fire {
                            fired_timers.push((t.0, t.2));
                            t.2 = t.2.saturating_add(t.1.max(1));
                        }
                    }
                }
                core.event_ns = min_fire;
                need_flush = aux_cb || !core.pending_callbacks.is_empty();
                break;
            }
        }

        *i += 1;

        // 1. Drain EventClock auxiliary events strictly BEFORE this tick:
        //    (all events with ts < rec.ts_ns, plus pre-tick priority < 2 at ts == rec.ts_ns)
        let mut aux_cb = false;
        if rec.ts_ns >= state.aux_sched.next_ts()
            && state
                .aux_sched
                .drain_due(core, rec.ts_ns, 1, &mut state.daily)?
        {
            aux_cb = true;
        }

        // 2. Implicit UTC day-roll lifecycle (uses prior Day 1 `state.last_ts_ns` BEFORE overwriting!)
        if maybe_implicit_utc_day_roll(core, state, n_syms, is_warmup, rec.ts_ns)? {
            aux_cb = true;
        }
        state.last_ts_ns = rec.ts_ns;
        state.had_tick_in_run = true;

        if !is_warmup && rec.ts_ns >= state.next_bucket_ns {
            if state.next_bucket_ns == i64::MIN {
                let aligned =
                    (rec.ts_ns.div_euclid(state.bucket_ns) + 1).saturating_mul(state.bucket_ns);
                state.next_bucket_ns = if aligned.saturating_sub(rec.ts_ns) < state.bucket_ns / 2 {
                    aligned.saturating_add(state.bucket_ns)
                } else {
                    aligned
                };
            } else {
                let eq = core.current_equity();
                state.subdaily_times.push(state.next_bucket_ns);
                state.subdaily_equity.push(eq);
                let q_snap = core.event_quotes.clone();
                let fx_snap = core.fx_cache.clone();
                let mfx_snap = core.margin_fx_cache.clone();
                let liq = core.liquidation_possible;
                core.ledger
                    .update_intraday_peaks(eq, &q_snap, &fx_snap, &mfx_snap, liq);
                let steps = (rec.ts_ns - state.next_bucket_ns) / state.bucket_ns + 1;
                state.next_bucket_ns = state
                    .next_bucket_ns
                    .saturating_add(steps.saturating_mul(state.bucket_ns));
            }
        }

        // 3. 100% full-tick venue matching, trailing stops, margin & liquidation!
        let has_venue_cb = core.process_tick_record(&rec, record_history)? || aux_cb;

        // 4. Drain same-timestamp post-tick EventClock events (Delisting=5, SessionClose=6 at ts == rec.ts_ns)
        let mut post_aux_cb = false;
        if rec.ts_ns >= state.aux_sched.next_ts()
            && state
                .aux_sched
                .drain_due(core, rec.ts_ns, 6, &mut state.daily)?
        {
            post_aux_cb = true;
        }

        // 5. Multi-TF bar aggregation (strictly post-close emission: close_time_ns <= rec.ts_ns!)
        if has_bar_aggs {
            let sidx = rec.symbol_idx as usize;
            for (rank, agg) in &mut core.bar_aggregators {
                if n_syms > 1 {
                    for b in agg.flush_closed(rec.ts_ns) {
                        closed_bars.push((*rank, b));
                    }
                }
                let closed = if rec.kind == 0 {
                    agg.on_quote(sidx, rec.ts_ns, rec.price_a, rec.price_b, rec.aux as f64)
                } else {
                    agg.on_trade(sidx, rec.ts_ns, rec.price_a, rec.price_b, rec.aux as i8)
                };
                if let Some(b) = closed {
                    closed_bars.push((*rank, b));
                }
            }
        }

        // 6. Check whether strategy callback should fire on this tick
        let want_py_cb = !core.ledger.bankrupt
            && ((rec.kind == 0 && has_on_tick) || (rec.kind == 1 && has_on_trade));
        let passes_throttle = if !want_py_cb {
            false
        } else if state.pure_time_throttle {
            if rec.ts_ns >= state.next_throttle_ns {
                state.next_throttle_ns = rec.ts_ns.saturating_add(throttle_ns);
                true
            } else {
                false
            }
        } else {
            let ref_px = if rec.kind == 0 {
                0.5 * (rec.price_a + rec.price_b)
            } else {
                rec.price_a
            };
            let tr_sz = if rec.kind == 1 { rec.price_b } else { 0.0 };
            state
                .throttle
                .should_dispatch(rec.symbol_idx as usize, rec.ts_ns, ref_px, tr_sz)
        };

        if has_venue_cb
            || post_aux_cb
            || !fired_timers.is_empty()
            || !closed_bars.is_empty()
            || passes_throttle
        {
            need_flush = has_venue_cb || post_aux_cb;
            if passes_throttle {
                cb_rec = Some(rec);
            }
            break;
        }
    }

    Ok(ScanStop {
        cb_rec,
        need_flush,
        fired_timers,
        closed_bars,
        cancelled,
    })
}

pub fn run_tick_driver<H: StrategyHost>(
    core_cell: &CoreCell,
    source: TickSource<'_>,
    host: &mut H,
    record_history: bool,
    subdaily_bucket_ns: i64,
) -> Result<TickRunOutput, H::Error> {
    run_tick_driver_windowed(
        core_cell,
        source,
        host,
        record_history,
        subdaily_bucket_ns,
        None,
        None,
    )
}

#[allow(clippy::too_many_arguments)]
pub fn run_tick_driver_windowed<H: StrategyHost>(
    core_cell: &CoreCell,
    mut source: TickSource<'_>,
    host: &mut H,
    record_history: bool,
    subdaily_bucket_ns: i64,
    window_start_ns: Option<i64>,
    window_end_ns: Option<i64>,
) -> Result<TickRunOutput, H::Error> {
    let (
        n_syms,
        symbols,
        throttle_ns,
        min_px_delta,
        min_tr_sz,
        has_on_tick,
        has_on_trade,
        has_on_timer,
        has_bar_aggs,
        lightweight,
        is_warmup,
        carried_day_ord,
        aux_sched,
    ) = {
        let mut core = core_cell.borrow_mut();
        let sched = AuxEventScheduler::from_core(&mut core, window_start_ns);
        if !core.warmup_mode {
            if let Some(ws) = window_start_ns {
                for t in &mut core.timers {
                    if t.2 < ws {
                        let step = t.1.max(1) as i128;
                        let diff = (ws as i128) - (t.2 as i128);
                        let n = (diff + step - 1) / step;
                        let advanced = (t.2 as i128) + n * step;
                        t.2 = advanced.clamp(i64::MIN as i128, i64::MAX as i128) as i64;
                    }
                }
            }
        }
        let carried_day = if !core.warmup_mode && !sched.has_explicit_session_close {
            core.prev_session_id
                .iter()
                .copied()
                .filter(|&v| v >= 0)
                .max()
                .unwrap_or(-1)
        } else {
            -1
        };
        (
            core.ledger.specs.len(),
            core.ledger
                .specs
                .iter()
                .map(|s| s.symbol.clone())
                .collect::<Vec<_>>(),
            core.config.throttle_ns,
            core.config.min_price_delta,
            core.config.min_trade_size,
            core.hooks.on_tick,
            core.hooks.on_trade,
            core.hooks.on_timer,
            !core.bar_aggregators.is_empty(),
            core.config.lightweight,
            core.warmup_mode,
            carried_day,
            sched,
        )
    };

    let bucket_ns = subdaily_bucket_ns.max(1_000_000_000);
    let pure_time_throttle =
        throttle_ns > 0 && min_px_delta <= 0.0 && min_tr_sz <= 0.0 && n_syms == 1;
    let every_tick_py_cb = !is_warmup
        && (has_on_tick || has_on_trade)
        && throttle_ns == 0
        && min_px_delta <= 0.0
        && min_tr_sz <= 0.0;

    let mut state = TickLoopState {
        throttle: ThrottleFilter::new(n_syms, throttle_ns, min_px_delta, min_tr_sz),
        aux_sched,
        daily: DailySnapshotRecorder::new(),
        bucket_ns,
        next_bucket_ns: i64::MIN,
        subdaily_times: Vec::new(),
        subdaily_equity: Vec::new(),
        last_day_ord: carried_day_ord,
        had_tick_in_run: false,
        next_day_ns: i64::MIN,
        last_ts_ns: 0,
        next_cancel_check: 0,
        pure_time_throttle,
        next_throttle_ns: i64::MIN,
        all_syms: (0..n_syms).collect(),
    };

    let mut cancelled = false;
    let mut slice_done = false;

    loop {
        let chunk: &[TickRecord] = match &mut source {
            TickSource::Parquet(stream) => {
                // Always release host lock (GIL) during Parquet I/O & decompression!
                let n_loaded = host
                    .allow_unblocked(|| stream.load_next_chunk())
                    .map_err(H::engine_error)?;
                if n_loaded == 0 {
                    break;
                }
                stream.current_chunk()
            }
            TickSource::Slice(s) => {
                if slice_done || s.is_empty() {
                    break;
                }
                slice_done = true;
                *s
            }
        };

        let mut i = 0;
        let len = chunk.len();
        let fast_every_tick = every_tick_py_cb
            && ((chunk[0].kind == 0 && has_on_tick) || (chunk[0].kind == 1 && has_on_trade));
        while i < len {
            let stop = if !fast_every_tick {
                // Release GIL across the entire pure-Rust scan window!
                host.allow_unblocked(|| {
                    let mut core = core_cell.borrow_mut();
                    scan_tick_chunk(
                        &mut core,
                        chunk,
                        &mut i,
                        &mut state,
                        n_syms,
                        throttle_ns,
                        has_on_tick,
                        has_on_trade,
                        has_on_timer,
                        has_bar_aggs,
                        record_history,
                    )
                })
                .map_err(H::engine_error)?
            } else {
                // Tight every-tick Python callback fast path: CPython's eval_breaker handles
                // deterministic GIL handoff on each Python callback without resetting switch_number.
                let mut core = core_cell.borrow_mut();
                scan_tick_chunk(
                    &mut core,
                    chunk,
                    &mut i,
                    &mut state,
                    n_syms,
                    throttle_ns,
                    has_on_tick,
                    has_on_trade,
                    has_on_timer,
                    has_bar_aggs,
                    record_history,
                )
                .map_err(H::engine_error)?
            };

            if i >= len {
                state.next_cancel_check = 0;
            }
            if stop.cancelled {
                cancelled = true;
                break;
            }

            // 1. Flush venue / accounting callbacks
            if stop.need_flush {
                flush_callbacks(core_cell, host, false)?;
            }

            // 1b. Dispatch strictly post-close multi-TF aggregated bars
            if !stop.closed_bars.is_empty() {
                if core_cell.borrow_mut().venue.take_order_state_dirty() {
                    host.sync_order_handles()?;
                }
                let mut bars = stop.closed_bars;
                bars.sort_by_key(|(rank, b)| (b.close_time_ns, *rank, b.symbol_idx));
                for (rank, b) in bars {
                    let sym = symbols.get(b.symbol_idx).map(String::as_str).unwrap_or("");
                    host.on_aggregated_bar(rank, &b, sym)?;
                    let has_post = {
                        let mut core = core_cell.borrow_mut();
                        core.drain_strategy_commands(false)
                            .map_err(H::engine_error)?;
                        !core.pending_callbacks.is_empty()
                    };
                    if has_post {
                        flush_callbacks(core_cell, host, false)?;
                    }
                }
            }

            // 2. Dispatch timers
            for (tid, fire_ns) in stop.fired_timers {
                if core_cell.borrow_mut().venue.take_order_state_dirty() {
                    host.sync_order_handles()?;
                }
                host.on_timer(tid, fire_ns)?;
                {
                    let mut core = core_cell.borrow_mut();
                    core.drain_strategy_commands(false)
                        .map_err(H::engine_error)?;
                }
                flush_callbacks(core_cell, host, false)?;
            }

            // 3. Dispatch `on_tick` or `on_trade`
            if let Some(rec) = stop.cb_rec {
                if core_cell.borrow_mut().venue.take_order_state_dirty() {
                    host.sync_order_handles()?;
                }
                let sym = symbols
                    .get(rec.symbol_idx as usize)
                    .map(String::as_str)
                    .unwrap_or("");
                if rec.kind == 0 {
                    host.on_tick(&rec, sym)?;
                } else {
                    host.on_trade(&rec, sym)?;
                }
                let has_post_cb = {
                    let mut core = core_cell.borrow_mut();
                    core.callbacks_dispatched += 1;
                    core.drain_strategy_commands(false)
                        .map_err(H::engine_error)?;
                    !core.pending_callbacks.is_empty()
                };
                if has_post_cb {
                    flush_callbacks(core_cell, host, false)?;
                }
            }
        }
        if cancelled {
            break;
        }
    }

    // Drain remaining auxiliary events strictly inside this window (`< window_end_ns`, or `<= last_ts_ns` if unbounded)
    let drain_up_to = match window_end_ns {
        Some(e) if is_warmup || state.last_ts_ns > 0 || core_cell.borrow().ledger.has_positions => {
            Some(e.saturating_sub(1))
        }
        None if state.last_ts_ns > 0 => Some(state.last_ts_ns),
        _ => None,
    };
    if !cancelled {
        if let Some(up_to) = drain_up_to {
            if up_to >= state.aux_sched.next_ts() {
                let need_flush = {
                    let mut core = core_cell.borrow_mut();
                    state
                        .aux_sched
                        .drain_due(&mut core, up_to, u16::MAX, &mut state.daily)
                        .map_err(H::engine_error)?
                };
                if need_flush {
                    flush_callbacks(core_cell, host, false)?;
                }
            }
        }
    }

    // Optional exit_at_end liquidation on pure-tick stream completion (skipped during warmup or cancellation)
    if !is_warmup && !cancelled {
        let need_exit_flush = {
            let mut core = core_cell.borrow_mut();
            if core.config.exit_at_end && !core.ledger.bankrupt && core.ledger.has_positions {
                core.close_all_positions_at_tick_end(state.last_ts_ns)
                    .map_err(H::engine_error)?;
                !core.pending_callbacks.is_empty()
            } else {
                false
            }
        };
        if need_exit_flush {
            flush_callbacks(core_cell, host, false)?;
        }
    }

    // Final equity snapshot & unified finalization (skipped during warmup pass!)
    let final_eq = if is_warmup {
        core_cell.borrow().current_equity()
    } else {
        let mut core = core_cell.borrow_mut();
        let eq = core.current_equity();
        let final_sid = if state.aux_sched.has_explicit_session_close {
            if state.daily.last_recorded_session_id >= 0 {
                state
                    .aux_sched
                    .active_window_session_id
                    .max(state.daily.last_recorded_session_id)
            } else if state.aux_sched.active_window_session_id >= 0 {
                state.aux_sched.active_window_session_id
            } else {
                state.last_day_ord
            }
        } else {
            state.last_day_ord
        };
        if final_sid >= 0 && state.last_ts_ns > 0 {
            state
                .daily
                .record_tick_day(&mut core, state.last_ts_ns, final_sid);
        }
        if state.last_ts_ns > 0 {
            let should_overwrite = state
                .subdaily_times
                .last()
                .is_some_and(|&prev_t| state.last_ts_ns.saturating_sub(prev_t) < state.bucket_ns / 2);
            if should_overwrite {
                if let (Some(last_t), Some(last_eq)) = (
                    state.subdaily_times.last_mut(),
                    state.subdaily_equity.last_mut(),
                ) {
                    *last_t = state.last_ts_ns;
                    *last_eq = eq;
                }
            } else {
                state.subdaily_times.push(state.last_ts_ns);
                state.subdaily_equity.push(eq);
            }
        }
        let q_snap = core.event_quotes.clone();
        let fx_snap = core.fx_cache.clone();
        let mfx_snap = core.margin_fx_cache.clone();
        let liq = core.liquidation_possible;
        core.ledger
            .update_intraday_peaks(eq, &q_snap, &fx_snap, &mfx_snap, liq);
        core.finalize_run(None, -1, state.last_ts_ns)
            .map_err(H::engine_error)?;
        eq
    };
    if !is_warmup && core_cell.borrow_mut().venue.take_order_state_dirty() {
        host.sync_order_handles()?;
    }

    Ok(TickRunOutput {
        final_equity: final_eq,
        daily_times_ns: state.daily.times_ns,
        daily_session_ids: state.daily.session_ids,
        daily_equity_pts: state.daily.equity_pts,
        gross_exposure: state.daily.gross_exposure,
        net_exposure: state.daily.net_exposure,
        margin_used: state.daily.margin_used,
        maint_margin: state.daily.maint_margin,
        cash_series: state.daily.cash_series,
        holdings_daily: state.daily.holdings_daily,
        subdaily_times_ns: state.subdaily_times,
        subdaily_equity_pts: state.subdaily_equity,
        subdaily_bucket_ns: bucket_ns,
        cancelled,
        lightweight,
    })
}
