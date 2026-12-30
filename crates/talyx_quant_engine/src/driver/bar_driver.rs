//! Bar / Magnifier / Intrabar-Tick simulation range driver.
use std::path::PathBuf;
use std::sync::Arc;

use crate::bar_data::BarMatrixData;
use crate::driver::snapshots::DailySnapshotRecorder;
use crate::driver::{flush_callbacks, CoreCell, StrategyHost};
use crate::event_clock::{MmapTickReader, ParquetTickStream};
use crate::types::{EventMode, IntrabarMode, OrderRs, TickRecord};

pub struct BarRangeOutput {
    pub equity_slice: Vec<f64>,
    pub daily_times_ns: Vec<i64>,
    pub daily_close_times_ns: Vec<i64>,
    pub daily_known_times_ns: Vec<i64>,
    pub daily_session_ids: Vec<i32>,
    pub daily_equity_pts: Vec<f64>,
    pub gross_exposure: Vec<f64>,
    pub net_exposure: Vec<f64>,
    pub margin_used: Vec<f64>,
    pub maint_margin: Vec<f64>,
    pub cash_series: Vec<f64>,
    pub holdings_daily: Vec<f64>,
    pub order_snapshot: Option<Vec<OrderRs>>,
    pub lightweight: bool,
}

#[allow(clippy::too_many_arguments)]
pub fn run_bar_range<H: StrategyHost>(
    core_cell: &CoreCell,
    data: &Arc<BarMatrixData>,
    host: &mut H,
    start_bar: usize,
    end_bar: usize,
    capture_bar: i64,
    tick_mmap_path: Option<String>,
    tick_parquet_files: Option<Vec<(String, u16)>>,
    tick_is_trade: bool,
) -> Result<BarRangeOutput, H::Error> {
    let n_bars = data.n_bars;
    let end_b = end_bar.min(n_bars);

    let mmap_reader_opt = match tick_mmap_path {
        Some(ref p) => Some(MmapTickReader::open(&PathBuf::from(p)).map_err(H::engine_error)?),
        None => None,
    };
    let mut pq_stream_opt = tick_parquet_files.map(|files| {
        let pairs: Vec<(PathBuf, u16)> = files
            .into_iter()
            .map(|(p, s)| (PathBuf::from(p), s))
            .collect();
        ParquetTickStream::new(pairs, tick_is_trade, None, None)
    });
    let mut mmap_cursor: usize = 0;
    let mut pq_peek: Option<TickRecord> = None;

    let mut equity_slice = Vec::with_capacity(end_b.saturating_sub(start_bar));
    let mut order_snapshot: Option<Vec<OrderRs>> = None;
    let mut daily = DailySnapshotRecorder::new();

    let (lightweight, trade_from_bar, intrabar_tick, cancel_flag, has_on_timer, has_strat_bar_cb) = {
        let mut core = core_cell.borrow_mut();
        if core.config.event_mode == EventMode::Bars
            && core.config.intrabar_mode == IntrabarMode::Ohlc
        {
            core.config.latency_ns = 0;
        }
        (
            core.config.lightweight,
            core.config.trade_from_bar,
            core.config.intrabar_mode == IntrabarMode::Tick,
            core.cancel_flag.clone(),
            core.hooks.on_timer,
            core.hooks.on_bars || core.hooks.on_bar,
        )
    };
    if intrabar_tick && mmap_reader_opt.is_none() && pq_stream_opt.is_none() {
        return Err(H::engine_error(
            "intrabar='tick' requires tick_mmap_path or tick_parquet_files; real-tick and OHLC fallback mixing is forbidden".to_string(),
        ));
    }
    let mut dispatched_bars: u64 = 0;

    for bar in start_bar..end_b {
        if cancel_flag.is_cancelled() {
            break;
        }

        let eq: f64;
        let mut should_call_strat = false;
        let mut due_timers: Vec<(u32, i64)> = Vec::new();

        if !intrabar_tick {
            let mut core = core_cell.borrow_mut();
            core.current_bar = bar as i64;
            if core.ledger.bankrupt {
                eq = 0.0;
            } else if bar < trade_from_bar {
                eq = core.ledger.cash;
                core.visible_bar = bar as i64;
            } else {
                core.phase1_open(data, bar).map_err(H::engine_error)?;
                if !core.pending_callbacks.is_empty() {
                    drop(core);
                    flush_callbacks(core_cell, host, true)?;
                    core = core_cell.borrow_mut();
                }

                if !core.ledger.bankrupt {
                    core.phase2_intraday(data, bar).map_err(H::engine_error)?;
                    if !core.pending_callbacks.is_empty() {
                        drop(core);
                        flush_callbacks(core_cell, host, true)?;
                        core = core_cell.borrow_mut();
                    }
                }

                eq = core.phase3_close(data, bar).map_err(H::engine_error)?;
                if !core.pending_callbacks.is_empty() {
                    drop(core);
                    flush_callbacks(core_cell, host, true)?;
                    core = core_cell.borrow_mut();
                }

                if !core.ledger.bankrupt {
                    core.visible_bar = bar as i64;
                    core.event_ns = data.known_times_ns[bar];
                    if !core.warmup_mode && has_on_timer && !core.timers.is_empty() {
                        let now = core.event_ns;
                        for t in &mut core.timers {
                            while t.2 <= now {
                                due_timers.push((t.0, t.2));
                                t.2 = t.2.saturating_add(t.1);
                            }
                        }
                    }
                    should_call_strat = has_strat_bar_cb;
                }
            }
            drop(core);
        } else {
            // Intrabar-Tick hybrid path (with GIL-free pure-Rust intrabar tick scan!)
            let (is_bankrupt, before_trade) = {
                let mut core = core_cell.borrow_mut();
                core.current_bar = bar as i64;
                (core.ledger.bankrupt, bar < trade_from_bar)
            };
            if is_bankrupt {
                eq = 0.0;
            } else if before_trade {
                let mut core = core_cell.borrow_mut();
                eq = core.ledger.cash;
                core.visible_bar = bar as i64;
            } else {
                let need_flush_p1 = {
                    let mut core = core_cell.borrow_mut();
                    core.phase1_open(data, bar).map_err(H::engine_error)?;
                    !core.pending_callbacks.is_empty()
                };
                if need_flush_p1 {
                    flush_callbacks(core_cell, host, false)?;
                }

                if !core_cell.borrow().ledger.bankrupt {
                    let open_ns = data.open_times_ns[bar];
                    let close_ns = data.close_times_ns[bar];
                    if let Some(ref reader) = mmap_reader_opt {
                        let recs = reader.records();
                        loop {
                            let need_cb = host
                                .allow_unblocked(|| -> Result<bool, String> {
                                    let mut core = core_cell.borrow_mut();
                                    while mmap_cursor < recs.len()
                                        && recs[mmap_cursor].ts_ns < open_ns
                                    {
                                        mmap_cursor += 1;
                                    }
                                    while mmap_cursor < recs.len()
                                        && recs[mmap_cursor].ts_ns < close_ns
                                    {
                                        if core.cancel_flag.is_cancelled() || core.ledger.bankrupt {
                                            return Ok(false);
                                        }
                                        let rec = recs[mmap_cursor];
                                        if core.has_funding && core.next_funding_ns <= rec.ts_ns {
                                            core.settle_mid_bar_funding_up_to(
                                                data, bar, rec.ts_ns, true,
                                            )?;
                                            if !core.pending_callbacks.is_empty() {
                                                return Ok(true);
                                            }
                                            if core.ledger.bankrupt {
                                                return Ok(false);
                                            }
                                        }
                                        mmap_cursor += 1;
                                        if core.process_tick_record_with_bar(
                                            &rec,
                                            false,
                                            Some(data),
                                        )? {
                                            return Ok(true);
                                        }
                                    }
                                    Ok(false)
                                })
                                .map_err(H::engine_error)?;
                            if need_cb {
                                flush_callbacks(core_cell, host, false)?;
                                if core_cell.borrow().ledger.bankrupt {
                                    break;
                                }
                            } else {
                                break;
                            }
                        }
                    } else if let Some(ref mut stream) = pq_stream_opt {
                        loop {
                            let need_cb = host
                                .allow_unblocked(|| -> Result<bool, String> {
                                    let mut core = core_cell.borrow_mut();
                                    loop {
                                        if core.cancel_flag.is_cancelled() || core.ledger.bankrupt {
                                            return Ok(false);
                                        }
                                        let next_rec = if let Some(r) = pq_peek.take() {
                                            Some(r)
                                        } else {
                                            stream.next_tick()?
                                        };
                                        let Some(rec) = next_rec else {
                                            return Ok(false);
                                        };
                                        if rec.ts_ns < open_ns {
                                            continue;
                                        }
                                        if rec.ts_ns >= close_ns {
                                            pq_peek = Some(rec);
                                            return Ok(false);
                                        }
                                        if core.has_funding && core.next_funding_ns <= rec.ts_ns {
                                            core.settle_mid_bar_funding_up_to(
                                                data, bar, rec.ts_ns, true,
                                            )?;
                                            if !core.pending_callbacks.is_empty() {
                                                pq_peek = Some(rec);
                                                return Ok(true);
                                            }
                                            if core.ledger.bankrupt {
                                                return Ok(false);
                                            }
                                        }
                                        if core.process_tick_record_with_bar(
                                            &rec,
                                            false,
                                            Some(data),
                                        )? {
                                            return Ok(true);
                                        }
                                    }
                                })
                                .map_err(H::engine_error)?;
                            if need_cb {
                                flush_callbacks(core_cell, host, false)?;
                                if core_cell.borrow().ledger.bankrupt {
                                    break;
                                }
                            } else {
                                break;
                            }
                        }
                    }
                    // Settle any remaining mid-bar funding strictly `< close_ns` after the bar's ticks
                    let need_flush_fund = {
                        let mut core = core_cell.borrow_mut();
                        if !core.ledger.bankrupt {
                            core.settle_mid_bar_funding(data, bar)
                                .map_err(H::engine_error)?;
                        }
                        !core.pending_callbacks.is_empty()
                    };
                    if need_flush_fund {
                        flush_callbacks(core_cell, host, false)?;
                    }
                }

                let need_flush_p3: bool;
                {
                    let mut core = core_cell.borrow_mut();
                    eq = core.phase3_close(data, bar).map_err(H::engine_error)?;
                    need_flush_p3 = !core.pending_callbacks.is_empty();
                }
                if need_flush_p3 {
                    flush_callbacks(core_cell, host, false)?;
                }

                let mut core = core_cell.borrow_mut();
                if !core.ledger.bankrupt {
                    core.visible_bar = bar as i64;
                    core.event_ns = data.known_times_ns[bar];
                    if !core.warmup_mode && has_on_timer && !core.timers.is_empty() {
                        let now = core.event_ns;
                        for t in &mut core.timers {
                            while t.2 <= now {
                                due_timers.push((t.0, t.2));
                                t.2 = t.2.saturating_add(t.1);
                            }
                        }
                    }
                    should_call_strat = has_strat_bar_cb;
                }
            }
        }

        if !due_timers.is_empty() {
            for (tid, fire_ns) in due_timers {
                host.on_timer(tid, fire_ns)?;
                if host.take_has_pending_cmds() {
                    let need_flush = {
                        let mut core = core_cell.borrow_mut();
                        core.drain_strategy_commands(!intrabar_tick)
                            .map_err(H::engine_error)?;
                        !core.pending_callbacks.is_empty()
                    };
                    if need_flush {
                        flush_callbacks(core_cell, host, !intrabar_tick)?;
                    }
                }
            }
        }

        if should_call_strat {
            host.on_bar_step(bar)?;
            dispatched_bars += 1;
            if host.take_has_pending_cmds() {
                let need_flush = {
                    let mut core = core_cell.borrow_mut();
                    core.drain_strategy_commands(!intrabar_tick)
                        .map_err(H::engine_error)?;
                    !core.pending_callbacks.is_empty()
                };
                if need_flush {
                    flush_callbacks(core_cell, host, !intrabar_tick)?;
                }
            }
        }

        if capture_bar == bar as i64 {
            order_snapshot = Some(core_cell.borrow().venue.all_orders_slice().to_vec());
        }

        equity_slice.push(eq);

        let is_session_end =
            bar >= trade_from_bar && (data.session_ends[bar] || bar + 1 == end_b);
        if is_session_end {
            let core = core_cell.borrow();
            daily.record_bar_day(&core, data, bar, eq, lightweight);
        }
    }

    if dispatched_bars > 0 {
        core_cell.borrow_mut().callbacks_dispatched += dispatched_bars;
    }

    // Explicit munmap BEFORE return (Windows file lock discipline!)
    drop(mmap_reader_opt);
    drop(pq_stream_opt);

    Ok(BarRangeOutput {
        equity_slice,
        daily_times_ns: daily.times_ns,
        daily_close_times_ns: daily.close_times_ns,
        daily_known_times_ns: daily.known_times_ns,
        daily_session_ids: daily.session_ids,
        daily_equity_pts: daily.equity_pts,
        gross_exposure: daily.gross_exposure,
        net_exposure: daily.net_exposure,
        margin_used: daily.margin_used,
        maint_margin: daily.maint_margin,
        cash_series: daily.cash_series,
        holdings_daily: daily.holdings_daily,
        order_snapshot,
        lightweight,
    })
}
