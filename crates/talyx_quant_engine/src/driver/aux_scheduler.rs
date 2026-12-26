//! EventClock-driven auxiliary event scheduler for pure tick / trade simulation mode.
use std::collections::HashMap;

use crate::driver::snapshots::DailySnapshotRecorder;
use crate::engine::SimulationCore;
use crate::event_clock::{EventClock, MarketEvent};
use crate::types::{TickAuxData, DAY_NS};

const STREAM_FX: usize = 0;
const STREAM_FUNDING: usize = 1;
const STREAM_CA: usize = 2;
const STREAM_SESSION: usize = 3;
const STREAM_DELIST: usize = 4;
const STREAM_MARK: usize = 5;
const STREAM_INDEX: usize = 6;

#[inline]
fn encode_stream(kind: usize, sym: usize) -> usize {
    (kind << 16) | (sym & 0xFFFF)
}

#[inline]
fn decode_stream(stream_id: usize) -> (usize, usize) {
    (stream_id >> 16, stream_id & 0xFFFF)
}

pub(super) struct AuxEventScheduler {
    clock: EventClock,
    aux: TickAuxData,
    fx_idx: Vec<usize>,
    funding_idx: Vec<usize>,
    ca_idx: Vec<usize>,
    sess_idx: Vec<usize>,
    mark_idx: Vec<usize>,
    index_idx: Vec<usize>,
    pub(super) has_explicit_session_close: bool,
    pub(super) active_window_session_id: i32,
}

impl AuxEventScheduler {
    pub(super) fn from_core(core: &mut SimulationCore, window_start_ns: Option<i64>) -> Self {
        let n_syms = core.ledger.specs.len();
        let aux = core
            .tick_aux
            .clone()
            .unwrap_or_else(|| TickAuxData::empty(n_syms));
        let has_explicit_session_close = aux
            .session_boundaries
            .iter()
            .any(|v| v.iter().any(|b| !b.is_open));

        let mut sched = Self {
            clock: EventClock::new(),
            aux,
            fx_idx: vec![0; n_syms],
            funding_idx: vec![0; n_syms],
            ca_idx: vec![0; n_syms],
            sess_idx: vec![0; n_syms],
            mark_idx: vec![0; n_syms],
            index_idx: vec![0; n_syms],
            has_explicit_session_close,
            active_window_session_id: -1,
        };

        for s in 0..n_syms {
            if let Some(start) = window_start_ns {
                // 1. Causal FX: fast-forward past `< start` and apply latest effective FX rate to core
                if s < sched.aux.fx_events.len() {
                    let mut idx = 0;
                    while idx < sched.aux.fx_events[s].len()
                        && sched.aux.fx_events[s][idx].time_ns < start
                    {
                        let ev = &sched.aux.fx_events[s][idx];
                        core.apply_fx_event(s, ev.fx_rate, ev.tax_fx_rate, ev.margin_fx_rate);
                        idx += 1;
                    }
                    sched.fx_idx[s] = idx;
                }
                // 1b. Causal Mark / Index reference prices: fast-forward `< start` and seed latest value
                if s < sched.aux.mark_events.len() {
                    let mut idx = 0;
                    let mut latest_mark: Option<f64> = None;
                    while idx < sched.aux.mark_events[s].len()
                        && sched.aux.mark_events[s][idx].time_ns < start
                    {
                        latest_mark = Some(sched.aux.mark_events[s][idx].price);
                        idx += 1;
                    }
                    sched.mark_idx[s] = idx;
                    if latest_mark.is_some() {
                        core.set_reference_prices(s, latest_mark, None);
                    }
                }
                if s < sched.aux.index_events.len() {
                    let mut idx = 0;
                    let mut latest_index: Option<f64> = None;
                    while idx < sched.aux.index_events[s].len()
                        && sched.aux.index_events[s][idx].time_ns < start
                    {
                        latest_index = Some(sched.aux.index_events[s][idx].price);
                        idx += 1;
                    }
                    sched.index_idx[s] = idx;
                    if latest_index.is_some() {
                        core.set_reference_prices(s, None, latest_index);
                    }
                }
                // 2. Funding: skip historical events `< start` without charging
                if s < sched.aux.funding_events.len() {
                    let mut idx = 0;
                    while idx < sched.aux.funding_events[s].len()
                        && sched.aux.funding_events[s][idx].time_ns < start
                    {
                        idx += 1;
                    }
                    sched.funding_idx[s] = idx;
                }
                // 3. Corporate Actions: skip historical events `< start` without mutating positions
                if s < sched.aux.corporate_actions.len() {
                    let mut idx = 0;
                    while idx < sched.aux.corporate_actions[s].len() {
                        let act = &sched.aux.corporate_actions[s][idx];
                        let ts_ns = if act.ex_time_ns > 0 {
                            act.ex_time_ns
                        } else {
                            (act.ex_session_id as i64 - 719_163).saturating_mul(DAY_NS)
                        };
                        if ts_ns < start {
                            idx += 1;
                        } else {
                            break;
                        }
                    }
                    sched.ca_idx[s] = idx;
                }
                // 4. Session boundaries: skip `< start` without firing swaps/interest/flat daily points;
                //    preserve latest session_id only if not already set by carry_snapshot / warmup.
                if s < sched.aux.session_boundaries.len() {
                    let mut idx = 0;
                    let mut last_skipped: Option<(i32, bool)> = None;
                    while idx < sched.aux.session_boundaries[s].len()
                        && sched.aux.session_boundaries[s][idx].time_ns < start
                    {
                        let b = &sched.aux.session_boundaries[s][idx];
                        last_skipped = Some((b.session_id, b.is_open));
                        idx += 1;
                    }
                    sched.sess_idx[s] = idx;
                    if let Some((sid, was_open)) = last_skipped {
                        if core.prev_session_id[s] == -1 {
                            core.prev_session_id[s] = sid;
                        }
                        // Only treat `sid` as active in this window if the session opened before `start`
                        // and has NOT yet closed before `start`.
                        if was_open {
                            sched.active_window_session_id =
                                sched.active_window_session_id.max(sid);
                        }
                    }
                }
            }

            sched.push_next_fx(s);
            sched.push_next_mark(s);
            sched.push_next_index(s);
            sched.push_next_funding(s);
            sched.push_next_ca(s);
            sched.push_next_session(s);
            if let Some(dl_ns) = core.ledger.specs[s].delisted_at_ns {
                if window_start_ns.is_none_or(|start| dl_ns >= start) {
                    sched.clock.push(
                        encode_stream(STREAM_DELIST, s),
                        MarketEvent::Delisting {
                            ts_ns: dl_ns,
                            symbol_idx: s,
                        },
                    );
                }
            }
        }
        sched
    }

    fn push_next_fx(&mut self, s: usize) {
        if s < self.aux.fx_events.len() && self.fx_idx[s] < self.aux.fx_events[s].len() {
            let ev = &self.aux.fx_events[s][self.fx_idx[s]];
            self.fx_idx[s] += 1;
            self.clock.push(
                encode_stream(STREAM_FX, s),
                MarketEvent::FxUpdate {
                    ts_ns: ev.time_ns,
                    symbol_idx: s,
                    fx_rate: ev.fx_rate,
                    tax_fx_rate: ev.tax_fx_rate,
                    margin_fx_rate: ev.margin_fx_rate,
                },
            );
        }
    }

    fn push_next_mark(&mut self, s: usize) {
        if s < self.aux.mark_events.len() && self.mark_idx[s] < self.aux.mark_events[s].len() {
            let ev = &self.aux.mark_events[s][self.mark_idx[s]];
            self.mark_idx[s] += 1;
            self.clock.push(
                encode_stream(STREAM_MARK, s),
                MarketEvent::MarkPrice {
                    ts_ns: ev.time_ns,
                    symbol_idx: s,
                    price: ev.price,
                },
            );
        }
    }

    fn push_next_index(&mut self, s: usize) {
        if s < self.aux.index_events.len() && self.index_idx[s] < self.aux.index_events[s].len() {
            let ev = &self.aux.index_events[s][self.index_idx[s]];
            self.index_idx[s] += 1;
            self.clock.push(
                encode_stream(STREAM_INDEX, s),
                MarketEvent::IndexPrice {
                    ts_ns: ev.time_ns,
                    symbol_idx: s,
                    price: ev.price,
                },
            );
        }
    }

    fn push_next_funding(&mut self, s: usize) {
        if s < self.aux.funding_events.len()
            && self.funding_idx[s] < self.aux.funding_events[s].len()
        {
            let ev = &self.aux.funding_events[s][self.funding_idx[s]];
            self.funding_idx[s] += 1;
            self.clock.push(
                encode_stream(STREAM_FUNDING, s),
                MarketEvent::Funding {
                    ts_ns: ev.time_ns,
                    symbol_idx: s,
                    rate: ev.rate,
                    mark_price: ev.mark_price,
                },
            );
        }
    }

    fn push_next_ca(&mut self, s: usize) {
        if s < self.aux.corporate_actions.len()
            && self.ca_idx[s] < self.aux.corporate_actions[s].len()
        {
            let act = self.aux.corporate_actions[s][self.ca_idx[s]].clone();
            self.ca_idx[s] += 1;
            let ts_ns = if act.ex_time_ns > 0 {
                act.ex_time_ns
            } else {
                (act.ex_session_id as i64 - 719_163).saturating_mul(DAY_NS)
            };
            self.clock.push(
                encode_stream(STREAM_CA, s),
                MarketEvent::CorporateAction {
                    ts_ns,
                    symbol_idx: s,
                    action: act,
                },
            );
        }
    }

    fn push_next_session(&mut self, s: usize) {
        if s < self.aux.session_boundaries.len()
            && self.sess_idx[s] < self.aux.session_boundaries[s].len()
        {
            let b = &self.aux.session_boundaries[s][self.sess_idx[s]];
            self.sess_idx[s] += 1;
            let ev = if b.is_open {
                MarketEvent::SessionOpen {
                    ts_ns: b.time_ns,
                    symbol_idx: s,
                    session_id: b.session_id,
                }
            } else {
                MarketEvent::SessionClose {
                    ts_ns: b.time_ns,
                    symbol_idx: s,
                    session_id: b.session_id,
                    interest_days: b.interest_days.max(1),
                }
            };
            self.clock.push(encode_stream(STREAM_SESSION, s), ev);
        }
    }

    #[inline]
    pub(super) fn next_ts(&self) -> i64 {
        self.clock.peek_ts().unwrap_or(i64::MAX)
    }

    /// Drain all auxiliary events due before or at `(up_to_ns, max_priority)`.
    /// Returns `Ok(true)` if any callbacks were queued into `core.pending_callbacks`.
    pub(super) fn drain_due(
        &mut self,
        core: &mut SimulationCore,
        up_to_ns: i64,
        max_priority: u16,
        daily: &mut DailySnapshotRecorder,
    ) -> Result<bool, String> {
        let mut produced_cb = false;
        while let Some((ts, prio)) = self.clock.peek_ts_priority() {
            if ts > up_to_ns || (ts == up_to_ns && prio > max_priority) {
                break;
            }
            let Some((stream_id, ev)) = self.clock.pop() else {
                break;
            };
            let (kind, s) = decode_stream(stream_id);
            match kind {
                STREAM_FX => self.push_next_fx(s),
                STREAM_MARK => self.push_next_mark(s),
                STREAM_INDEX => self.push_next_index(s),
                STREAM_FUNDING => self.push_next_funding(s),
                STREAM_CA => self.push_next_ca(s),
                STREAM_SESSION => self.push_next_session(s),
                _ => {}
            }

            // Skip trading/accounting mutations while warming up indicators, except FX & session tracking
            let saved_ns = core.event_ns;
            core.event_ns = ts;
            match ev {
                MarketEvent::FxUpdate {
                    symbol_idx,
                    fx_rate,
                    tax_fx_rate,
                    margin_fx_rate,
                    ..
                } => {
                    core.apply_fx_event(symbol_idx, fx_rate, tax_fx_rate, margin_fx_rate);
                }
                MarketEvent::SessionOpen {
                    ts_ns,
                    symbol_idx,
                    session_id,
                } => {
                    if !core.warmup_mode {
                        self.active_window_session_id =
                            self.active_window_session_id.max(session_id);
                        core.apply_session_open_tick(symbol_idx, ts_ns, session_id)?;
                    } else {
                        core.prev_session_id[symbol_idx] = session_id;
                    }
                }
                MarketEvent::CorporateAction {
                    ts_ns,
                    symbol_idx,
                    action,
                } => {
                    if !core.warmup_mode {
                        core.apply_corporate_action(
                            None,
                            symbol_idx,
                            &action,
                            core.current_bar,
                            ts_ns,
                        )?;
                    }
                }
                MarketEvent::MarkPrice {
                    symbol_idx, price, ..
                } => {
                    core.apply_mark_price_tick(symbol_idx, price)?;
                }
                MarketEvent::IndexPrice {
                    symbol_idx, price, ..
                } => {
                    core.apply_index_price_tick(symbol_idx, price)?;
                }
                MarketEvent::Funding {
                    ts_ns,
                    symbol_idx,
                    rate,
                    mark_price,
                } => {
                    if !core.warmup_mode {
                        core.apply_single_funding_tick(symbol_idx, ts_ns, rate, mark_price)?;
                    }
                }
                MarketEvent::Delisting { ts_ns, symbol_idx } => {
                    if !core.warmup_mode {
                        core.apply_delisting_forced_close(
                            None,
                            core.current_bar,
                            symbol_idx,
                            ts_ns,
                        )?;
                    }
                }
                MarketEvent::SessionClose {
                    ts_ns,
                    symbol_idx,
                    session_id,
                    interest_days,
                } => {
                    if !core.warmup_mode {
                        self.active_window_session_id =
                            self.active_window_session_id.max(session_id);
                        let mut id_map = HashMap::with_capacity(1);
                        id_map.insert(symbol_idx, interest_days);
                        core.on_session_close_accounting(
                            None,
                            core.current_bar,
                            ts_ns,
                            session_id,
                            &[symbol_idx],
                            Some(&id_map),
                        )?;
                        if session_id >= daily.last_recorded_session_id {
                            daily.record_tick_day(core, ts_ns, session_id);
                        }
                    }
                }
                MarketEvent::MagnifierBar { .. }
                | MarketEvent::QuoteTick { .. }
                | MarketEvent::TradeTick { .. }
                | MarketEvent::BookSnapshot { .. }
                | MarketEvent::BarClose { .. }
                | MarketEvent::Timer { .. } => {}
            }
            core.event_ns = saved_ns;
            if !core.pending_callbacks.is_empty() {
                produced_cb = true;
            }
        }
        Ok(produced_cb)
    }
}
