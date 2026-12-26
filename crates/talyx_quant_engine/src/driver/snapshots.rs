//! Daily exposure, margin, cash, and holdings snapshot recorder shared by bar & tick drivers.
use crate::bar_data::BarMatrixData;
use crate::engine::SimulationCore;
use crate::ledger::QuoteVal;

#[derive(Default)]
pub(super) struct DailySnapshotRecorder {
    pub(super) times_ns: Vec<i64>,
    pub(super) close_times_ns: Vec<i64>,
    pub(super) known_times_ns: Vec<i64>,
    pub(super) session_ids: Vec<i32>,
    pub(super) equity_pts: Vec<f64>,
    pub(super) gross_exposure: Vec<f64>,
    pub(super) net_exposure: Vec<f64>,
    pub(super) margin_used: Vec<f64>,
    pub(super) maint_margin: Vec<f64>,
    pub(super) cash_series: Vec<f64>,
    pub(super) holdings_daily: Vec<f64>,
    pub(super) last_recorded_session_id: i32,
}

impl DailySnapshotRecorder {
    pub(super) fn new() -> Self {
        Self {
            last_recorded_session_id: i32::MIN,
            ..Default::default()
        }
    }

    pub(super) fn record_bar_day(
        &mut self,
        core: &SimulationCore,
        data: &BarMatrixData,
        bar: usize,
        eq: f64,
        lightweight: bool,
    ) {
        self.times_ns.push(data.open_times_ns[bar]);
        self.close_times_ns.push(data.close_times_ns[bar]);
        self.known_times_ns.push(data.known_times_ns[bar]);
        self.session_ids.push(data.daily_day_ids[bar]);
        self.equity_pts.push(eq);
        if lightweight {
            return;
        }
        let n_syms = data.n_syms;
        let mut long_mv = 0.0;
        let mut short_mv = 0.0;
        let mut snap_q = vec![QuoteVal::from_single(0.0); n_syms];
        for s in 0..n_syms {
            let net_q = core.ledger.net_qty_for_symbol(s);
            self.holdings_daily.push(net_q);
            let px = if data.is_valid(bar, s) {
                data.raw_close_at(bar, s)
            } else {
                core.ledger
                    .positions
                    .iter()
                    .find(|p| p.symbol_idx == s && p.last_valid_price > 0.0)
                    .map_or(0.0, |p| p.last_valid_price)
            };
            snap_q[s] = QuoteVal::from_single(px);
            let fx = core.fx_cache[s];
            let mult = core.ledger.specs[s].contract_multiplier;
            for p in &core.ledger.positions {
                if p.symbol_idx == s {
                    if p.qty > 0.0 {
                        long_mv += p.qty * mult * px * fx;
                    } else if p.qty < 0.0 {
                        short_mv += p.qty.abs() * mult * px * fx;
                    }
                }
            }
        }
        if eq > 0.0 {
            self.gross_exposure.push((long_mv + short_mv) / eq);
            self.net_exposure.push((long_mv - short_mv) / eq);
        } else {
            self.gross_exposure.push(0.0);
            self.net_exposure.push(0.0);
        }
        self.cash_series.push(core.ledger.cash);
        self.margin_used.push(core.ledger.initial_margin_at(
            &snap_q,
            &core.fx_cache,
            &core.margin_fx_cache,
        ));
        self.maint_margin.push(core.ledger.maintenance_margin_at(
            &snap_q,
            &core.fx_cache,
            &core.margin_fx_cache,
        ));
    }

    pub(super) fn record_tick_day(&mut self, core: &mut SimulationCore, ts_ns: i64, session_id: i32) {
        if session_id < self.last_recorded_session_id {
            return;
        }
        let eq = core.current_equity();
        let overwrite = if session_id == self.last_recorded_session_id {
            if let (Some(last_t), Some(last_eq)) =
                (self.times_ns.last_mut(), self.equity_pts.last_mut())
            {
                *last_t = ts_ns;
                *last_eq = eq;
                true
            } else {
                false
            }
        } else {
            false
        };
        if !overwrite {
            self.times_ns.push(ts_ns);
            self.session_ids.push(session_id);
            self.equity_pts.push(eq);
            self.last_recorded_session_id = session_id;
        }

        let q_snap = core.event_quotes.clone();
        let fx_snap = core.fx_cache.clone();
        let mfx_snap = core.margin_fx_cache.clone();
        let liq = core.liquidation_possible;
        core.ledger
            .update_intraday_peaks(eq, &q_snap, &fx_snap, &mfx_snap, liq);

        if core.config.lightweight {
            return;
        }
        let n_syms = core.ledger.specs.len();
        if overwrite && self.holdings_daily.len() >= n_syms {
            let new_len = self.holdings_daily.len() - n_syms;
            self.holdings_daily.truncate(new_len);
        }
        let mut long_mv = 0.0;
        let mut short_mv = 0.0;
        for s in 0..n_syms {
            self.holdings_daily.push(core.ledger.net_qty_for_symbol(s));
            let fx = core.fx_cache[s];
            let mult = core.ledger.specs[s].contract_multiplier;
            for p in &core.ledger.positions {
                if p.symbol_idx == s && p.qty != 0.0 {
                    let px = crate::ledger::PortfolioLedger::safe_mark_price(q_snap[s], p);
                    if p.qty > 0.0 {
                        long_mv += p.qty * mult * px * fx;
                    } else if p.qty < 0.0 {
                        short_mv += p.qty.abs() * mult * px * fx;
                    }
                }
            }
        }
        let gross_exp = if eq > 0.0 {
            (long_mv + short_mv) / eq
        } else {
            0.0
        };
        let net_exp = if eq > 0.0 {
            (long_mv - short_mv) / eq
        } else {
            0.0
        };
        let cash_val = core.ledger.cash;
        let margin_u = core
            .ledger
            .initial_margin_at(&q_snap, &fx_snap, &mfx_snap);
        let maint_m = core
            .ledger
            .maintenance_margin_at(&q_snap, &fx_snap, &mfx_snap);
        if overwrite {
            if let (Some(last_g), Some(last_n), Some(last_c), Some(last_m), Some(last_mm)) = (
                self.gross_exposure.last_mut(),
                self.net_exposure.last_mut(),
                self.cash_series.last_mut(),
                self.margin_used.last_mut(),
                self.maint_margin.last_mut(),
            ) {
                *last_g = gross_exp;
                *last_n = net_exp;
                *last_c = cash_val;
                *last_m = margin_u;
                *last_mm = maint_m;
                return;
            }
        }
        self.gross_exposure.push(gross_exp);
        self.net_exposure.push(net_exp);
        self.cash_series.push(cash_val);
        self.margin_used.push(margin_u);
        self.maint_margin.push(maint_m);
    }
}
