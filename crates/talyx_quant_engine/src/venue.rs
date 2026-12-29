//! Component 2: `SimulatedVenue` — unified order book, latency timeline, command queue isolation,
//! Trailing Stop, Modify, Post-Only, OCO, Bracket, Quote/Trade tick matching, and OHLC hedged disambiguation.
use std::collections::{HashMap, VecDeque};

use crate::rules::{floor_to_step, mul_step, rel_tol, round_qty, split_qty_step};
use crate::types::{
    InstrumentSpecRs, OrderRequest, OrderRs, OrderSide, OrderStatus, OrderType, TimeInForce,
    TriggerBasis,
};

/// Shared parameter validation for order submission and order modification.
#[allow(clippy::too_many_arguments)]
pub fn validate_order_prices(
    order_type: OrderType,
    side: OrderSide,
    limit_price: f64,
    trigger_price: f64,
    stop_loss: f64,
    take_profit: f64,
    stop_limit_price: f64,
    trail_offset: f64,
    trail_pct: f64,
) -> Result<(), &'static str> {
    if !limit_price.is_finite()
        || !trigger_price.is_finite()
        || !stop_loss.is_finite()
        || !take_profit.is_finite()
        || !stop_limit_price.is_finite()
        || !trail_offset.is_finite()
        || !trail_pct.is_finite()
    {
        return Err("invalid_price");
    }
    if limit_price < 0.0
        || trigger_price < 0.0
        || stop_loss < 0.0
        || take_profit < 0.0
        || stop_limit_price < 0.0
        || trail_offset < 0.0
        || trail_pct < 0.0
    {
        return Err("invalid_price");
    }
    if side == OrderSide::Sell && trail_pct >= 1.0 {
        return Err("invalid_trail_pct");
    }
    let has_trail = trail_offset > 0.0 || trail_pct > 0.0;
    if order_type != OrderType::TrailingStop && has_trail && stop_loss > 0.0 {
        return Err("conflicting_stop_and_trail");
    }
    if order_type != OrderType::TrailingStop && side == OrderSide::Buy && trail_pct >= 1.0 {
        return Err("invalid_trail_pct");
    }
    match order_type {
        OrderType::Limit => {
            if limit_price <= 0.0 {
                return Err("invalid_limit_price");
            }
        }
        OrderType::StopMarket | OrderType::TakeProfit => {
            if trigger_price <= 0.0 {
                return Err("invalid_trigger_price");
            }
        }
        OrderType::StopLimit => {
            if trigger_price <= 0.0 || limit_price <= 0.0 {
                return Err("invalid_stop_limit_price");
            }
        }
        OrderType::TrailingStop => {
            if trail_offset <= 0.0 && trail_pct <= 0.0 && trigger_price <= 0.0 {
                return Err("invalid_trail_params");
            }
        }
        OrderType::Market => {}
    }
    Ok(())
}

const MAX_LIGHTWEIGHT_TERMINAL: usize = 4_096;

/// Stashed active books during bar walk-forward indicator warmup so strategies
/// never observe future carried orders prior to `te_s`.
pub struct VenueWarmupStash {
    open_orders: Vec<OrderRs>,
    queued_open_orders: Vec<OrderRs>,
    queued_close_orders: Vec<OrderRs>,
    pending_commands: Vec<VenueCommand>,
    in_flight_commands: Vec<VenueCommand>,
    has_open_orders: bool,
}

/// Command queued during a Python callback (zero `&mut` held across callback boundary).
#[derive(Clone, Debug)]
pub enum VenueCommand {
    Submit {
        order: OrderRs,
        effective_time_ns: i64,
        seq: u64,
    },
    Modify {
        order_id: u64,
        qty: Option<f64>,
        limit_price: Option<f64>,
        trigger_price: Option<f64>,
        stop_loss: Option<f64>,
        take_profit: Option<f64>,
        trail_offset: Option<f64>,
        trail_pct: Option<f64>,
        effective_time_ns: i64,
        seq: u64,
    },
    Cancel {
        order_id: u64,
        reason: String,
        effective_time_ns: i64,
        seq: u64,
    },
}

impl VenueCommand {
    #[inline]
    pub fn effective_time_ns(&self) -> i64 {
        match self {
            Self::Submit { effective_time_ns, .. }
            | Self::Modify { effective_time_ns, .. }
            | Self::Cancel { effective_time_ns, .. } => *effective_time_ns,
        }
    }

    /// Priority for commands arriving at identical `effective_time_ns`:
    /// Submit (0) -> Cancel (1) -> Modify (2), so Submit+Cancel at same timestamp admits then cancels cleanly before fill!
    #[inline]
    pub fn kind_rank(&self) -> u8 {
        match self {
            Self::Submit { .. } => 0,
            Self::Cancel { .. } => 1,
            Self::Modify { .. } => 2,
        }
    }

    #[inline]
    pub fn seq(&self) -> u64 {
        match self {
            Self::Submit { seq, .. } | Self::Modify { seq, .. } | Self::Cancel { seq, .. } => *seq,
        }
    }
}

/// Asynchronous order receipt / lifecycle notifications emitted to Python after Rust releases `&mut`.
#[derive(Clone, Debug)]
pub enum VenueEvent {
    OrderAccepted(OrderRs),
    OrderModified(OrderRs),
    OrderCancelled(OrderRs),
    OrderRejected(OrderRs),
    OrderStatusLegacy(OrderRs),
}

/// Tracking counters for simulation assumptions (OHLC ambiguity, stop-first, joint extremes).
#[derive(Clone, Copy, Debug, Default)]
pub struct AssumptionsCounters {
    pub stop_first: u64,
    pub joint_extremes: u64,
    pub hedged_ohlc_ambiguity: u64,
}

/// Order book and matching state for `SimulatedVenue`.
///
/// Active books (`open_orders`, `queued_*`, `all_orders`, command queues) are strictly private
/// so every state transition updates the O(1) `order_index` and streaming `terminal_outbox`
/// consistently without external mutation leaks.
pub struct SimulatedVenue {
    open_orders: Vec<OrderRs>,         // Limit / Stop / TP / StopLimit / TrailingStop / Tick-Market
    queued_open_orders: Vec<OrderRs>,  // Bar-mode nextOpen market orders
    queued_close_orders: Vec<OrderRs>, // Bar-mode nextClose market orders
    all_orders: Vec<OrderRs>,          // Complete order archive (or active-only when streaming_orders)
    order_index: HashMap<u64, usize>,  // O(1) order_id -> index in all_orders
    streaming_orders: bool,            // True when StreamingParquetSink is enabled
    terminal_outbox: Vec<OrderRs>,     // Terminal orders queued for immediate sink flush
    lightweight_terminal: HashMap<u64, OrderRs>, // Bounded terminal state cache for Order handles in lightweight mode
    lightweight_terminal_fifo: VecDeque<u64>,
    order_state_dirty: bool,

    /// Commands queued inside the currently executing strategy callback (drained immediately on return).
    pending_commands: Vec<VenueCommand>,
    /// Commands delayed by `latency_ns > 0`, waiting for `now_ns >= effective_time_ns`.
    in_flight_commands: Vec<VenueCommand>,

    pub next_order_id: u64,
    pub next_fill_id: u64,
    pub next_oco_id: u64,
    pub next_cmd_seq: u64,

    pub has_open_orders: bool,
    pub volume_used: HashMap<usize, f64>,
    /// Per-order per-day contract note `(day_ord, cumulative_notional, cumulative_tax)` for rounded stamp duty.
    pub tax_notes: HashMap<u64, (i32, f64, f64)>,
    pub assumptions: AssumptionsCounters,
}

impl SimulatedVenue {
    pub fn new() -> Self {
        Self {
            open_orders: Vec::new(),
            queued_open_orders: Vec::new(),
            queued_close_orders: Vec::new(),
            all_orders: Vec::new(),
            order_index: HashMap::new(),
            streaming_orders: false,
            terminal_outbox: Vec::new(),
            lightweight_terminal: HashMap::new(),
            lightweight_terminal_fifo: VecDeque::new(),
            order_state_dirty: false,
            pending_commands: Vec::new(),
            in_flight_commands: Vec::new(),
            next_order_id: 1,
            next_fill_id: 1,
            next_oco_id: 1,
            next_cmd_seq: 1,
            has_open_orders: false,
            volume_used: HashMap::new(),
            tax_notes: HashMap::new(),
            assumptions: AssumptionsCounters::default(),
        }
    }

    pub fn set_streaming_orders(&mut self, enabled: bool) {
        self.streaming_orders = enabled;
    }

    #[inline]
    pub fn has_terminal_outbox(&self) -> bool {
        !self.terminal_outbox.is_empty()
    }

    pub fn drain_terminal_orders(&mut self) -> Vec<OrderRs> {
        std::mem::take(&mut self.terminal_outbox)
    }

    pub fn drain_remaining_archived_orders(&mut self) -> Vec<OrderRs> {
        self.order_index.clear();
        std::mem::take(&mut self.all_orders)
    }

    #[inline]
    pub fn open_orders_slice(&self) -> &[OrderRs] {
        &self.open_orders
    }

    #[inline]
    pub fn all_orders_slice(&self) -> &[OrderRs] {
        &self.all_orders
    }

    #[inline]
    pub fn all_orders_len(&self) -> usize {
        self.all_orders.len()
    }

    #[inline]
    pub fn has_open_book(&self) -> bool {
        !self.open_orders.is_empty()
    }

    #[inline]
    pub fn has_queued_open(&self) -> bool {
        !self.queued_open_orders.is_empty()
    }

    #[inline]
    pub fn has_queued_close(&self) -> bool {
        !self.queued_close_orders.is_empty()
    }

    #[inline]
    pub fn has_in_flight(&self) -> bool {
        !self.in_flight_commands.is_empty()
    }

    pub fn find_open_order(&self, order_id: u64) -> Option<&OrderRs> {
        self.open_orders.iter().find(|o| o.order_id == order_id)
    }

    pub fn find_active_order(&self, order_id: u64) -> Option<&OrderRs> {
        self.open_orders
            .iter()
            .chain(self.queued_open_orders.iter())
            .chain(self.queued_close_orders.iter())
            .find(|o| o.order_id == order_id)
    }

    pub fn find_order_by_id(&self, order_id: u64) -> Option<&OrderRs> {
        if let Some(&idx) = self.order_index.get(&order_id) {
            return self.all_orders.get(idx);
        }
        self.lightweight_terminal
            .get(&order_id)
            .or_else(|| self.find_active_order(order_id))
            .or_else(|| self.terminal_outbox.iter().rev().find(|o| o.order_id == order_id))
            .or_else(|| {
                self.in_flight_commands
                    .iter()
                    .chain(self.pending_commands.iter())
                    .find_map(|c| match c {
                        VenueCommand::Submit { order, .. } if order.order_id == order_id => Some(order),
                        _ => None,
                    })
            })
    }

    #[inline]
    pub fn take_order_state_dirty(&mut self) -> bool {
        let d = self.order_state_dirty;
        self.order_state_dirty = false;
        d
    }

    pub fn mark_order_rested(&mut self, order_id: u64) {
        if let Some(o) = self.open_orders.iter_mut().find(|o| o.order_id == order_id) {
            o.rested_on_book = true;
        }
    }

    pub fn mark_order_rested_trade_through(
        &mut self,
        order_id: u64,
        ref_price: f64,
        lightweight: bool,
    ) {
        let snap = if let Some(o) = self.open_orders.iter_mut().find(|o| o.order_id == order_id) {
            o.rested_on_book = true;
            o.requires_trade_through = true;
            o.trade_through_ref_px = if ref_price.is_finite() && ref_price > 0.0 {
                match o.side {
                    OrderSide::Buy => o.limit_price.min(ref_price),
                    OrderSide::Sell => o.limit_price.max(ref_price),
                }
            } else {
                o.limit_price
            };
            Some(o.clone())
        } else {
            None
        };
        if let Some(s) = snap {
            self.sync_archive(&s, lightweight, false);
        }
    }

    pub fn has_order_with_basis(&self, sym_idx: usize, basis: TriggerBasis) -> bool {
        let matches = |o: &OrderRs| -> bool {
            if o.symbol_idx != sym_idx || o.status.is_terminal() {
                return false;
            }
            if o.trigger_basis == basis {
                return true;
            }
            let has_bracket = o.stop_loss > 0.0
                || o.take_profit > 0.0
                || o.trail_offset > 0.0
                || o.trail_pct > 0.0;
            has_bracket && o.stop_trigger_basis == basis
        };
        if self.open_orders.iter().any(matches) {
            return true;
        }
        self.in_flight_commands.iter().any(|cmd| match cmd {
            VenueCommand::Submit { order, .. } => matches(order),
            _ => false,
        })
    }

    pub fn stash_for_warmup(&mut self) -> VenueWarmupStash {
        let stash = VenueWarmupStash {
            open_orders: std::mem::take(&mut self.open_orders),
            queued_open_orders: std::mem::take(&mut self.queued_open_orders),
            queued_close_orders: std::mem::take(&mut self.queued_close_orders),
            pending_commands: std::mem::take(&mut self.pending_commands),
            in_flight_commands: std::mem::take(&mut self.in_flight_commands),
            has_open_orders: self.has_open_orders,
        };
        self.has_open_orders = false;
        stash
    }

    pub fn restore_from_warmup(&mut self, stash: VenueWarmupStash) {
        self.open_orders = stash.open_orders;
        self.queued_open_orders = stash.queued_open_orders;
        self.queued_close_orders = stash.queued_close_orders;
        self.pending_commands = stash.pending_commands;
        self.in_flight_commands = stash.in_flight_commands;
        self.has_open_orders = stash.has_open_orders;
    }

    fn record_lightweight_terminal(&mut self, order: &OrderRs) {
        if !self.lightweight_terminal.contains_key(&order.order_id) {
            while self.lightweight_terminal.len() >= MAX_LIGHTWEIGHT_TERMINAL {
                if let Some(evict_id) = self.lightweight_terminal_fifo.pop_front() {
                    self.lightweight_terminal.remove(&evict_id);
                } else {
                    break;
                }
            }
            self.lightweight_terminal_fifo.push_back(order.order_id);
        }
        self.lightweight_terminal
            .insert(order.order_id, order.clone());
    }

    pub fn set_order_reduce_only(&mut self, order_id: u64, val: bool) {
        for b in [
            &mut self.open_orders,
            &mut self.queued_open_orders,
            &mut self.queued_close_orders,
        ] {
            if let Some(o) = b.iter_mut().find(|o| o.order_id == order_id) {
                o.reduce_only = val;
                return;
            }
        }
    }

    pub fn set_order_reason(&mut self, order_id: u64, reason: &str) {
        for b in [
            &mut self.open_orders,
            &mut self.queued_open_orders,
            &mut self.queued_close_orders,
        ] {
            if let Some(o) = b.iter_mut().find(|o| o.order_id == order_id) {
                o.reason = reason.to_string();
                return;
            }
        }
    }

    pub fn push_internal_open_order(&mut self, order: OrderRs, lightweight: bool) {
        self.sync_archive(&order, lightweight, false);
        self.open_orders.push(order);
        self.has_open_orders = true;
    }

    pub fn record_rejected_order(&mut self, order: OrderRs, lightweight: bool) {
        self.sync_archive(&order, lightweight, true);
    }

    #[allow(clippy::too_many_arguments)]
    pub fn resize_attached_orders(
        &mut self,
        sym_idx: usize,
        position_id: u64,
        exclude_order_id: u64,
        by_position_id: bool,
        max_remaining: f64,
        lightweight: bool,
    ) {
        let mut modified: Vec<OrderRs> = Vec::new();
        let mut adjust_one = |attached: &mut OrderRs| {
            let matches = if by_position_id {
                attached.position_id != 0 && attached.position_id == position_id
            } else {
                attached.symbol_idx == sym_idx
                    && (attached.parent_id != 0
                        || (attached.is_strategy_risk_order && attached.reduce_only))
                    && (attached.position_id == 0 || attached.position_id == position_id)
            };
            if matches && attached.order_id != exclude_order_id && !attached.status.is_terminal() {
                let new_qty = attached.qty.min(attached.filled_qty + max_remaining.max(0.0));
                if (new_qty - attached.qty).abs() > rel_tol(attached.qty.max(new_qty)) {
                    attached.qty = new_qty;
                    modified.push(attached.clone());
                }
            }
        };
        for bucket in [
            &mut self.open_orders,
            &mut self.queued_open_orders,
            &mut self.queued_close_orders,
        ] {
            for attached in bucket.iter_mut() {
                adjust_one(attached);
            }
        }
        for cmd in &mut self.in_flight_commands {
            if let VenueCommand::Submit { order, .. } = cmd {
                adjust_one(order);
            }
        }
        for cmd in &mut self.pending_commands {
            if let VenueCommand::Submit { order, .. } = cmd {
                adjust_one(order);
            }
        }
        for o in &modified {
            self.sync_archive(o, lightweight, false);
        }
    }

    /// Resize non-terminal sibling orders in `oco_group` after a partial fill (keeping them active!).
    /// If `max_remaining <= 0.0`, cancels siblings instead.
    pub fn resize_oco_siblings(
        &mut self,
        filled_order_id: u64,
        oco_group: u64,
        max_remaining: f64,
        lightweight: bool,
    ) -> Vec<OrderRs> {
        if oco_group == 0 {
            return Vec::new();
        }
        if max_remaining <= 0.0 {
            return self.cancel_oco_siblings(filled_order_id, oco_group, lightweight);
        }
        let mut modified: Vec<OrderRs> = Vec::new();
        let mut resize_one = |o: &mut OrderRs| {
            if o.order_id != filled_order_id && o.oco_group == oco_group && !o.status.is_terminal() {
                let new_qty = o.qty.min(o.filled_qty + max_remaining);
                if (new_qty - o.qty).abs() > rel_tol(o.qty.max(new_qty)) {
                    o.qty = new_qty;
                    modified.push(o.clone());
                }
            }
        };
        for bucket in [
            &mut self.open_orders,
            &mut self.queued_open_orders,
            &mut self.queued_close_orders,
        ] {
            for o in bucket.iter_mut() {
                resize_one(o);
            }
        }
        for cmd in &mut self.in_flight_commands {
            if let VenueCommand::Submit { order, .. } = cmd {
                resize_one(order);
            }
        }
        for cmd in &mut self.pending_commands {
            if let VenueCommand::Submit { order, .. } = cmd {
                resize_one(order);
            }
        }
        for o in &modified {
            self.sync_archive(o, lightweight, false);
        }
        Vec::new()
    }

    /// Increment existing live bracket SL/TP child orders spawned by `parent_id` when the parent
    /// entry order fills across multiple partial tranches. Returns `(existing_sl_id, existing_tp_id)`.
    pub fn increment_bracket_children(
        &mut self,
        parent_id: u64,
        position_id: u64,
        delta_qty: f64,
        max_pos_abs: f64,
        lightweight: bool,
    ) -> (u64, u64) {
        if parent_id == 0 || delta_qty <= 0.0 {
            return (0, 0);
        }
        let mut sl_id = 0u64;
        let mut tp_id = 0u64;
        let mut modified: Vec<OrderRs> = Vec::new();
        let mut inc_one = |o: &mut OrderRs| {
            if o.parent_id == parent_id
                && !o.status.is_terminal()
                && (position_id == 0 || o.position_id == 0 || o.position_id == position_id)
            {
                let new_qty = (o.qty + delta_qty).min(o.filled_qty + max_pos_abs);
                if (new_qty - o.qty).abs() > rel_tol(o.qty.max(new_qty)) {
                    o.qty = new_qty;
                    modified.push(o.clone());
                }
                if o.order_type == OrderType::TakeProfit {
                    tp_id = o.order_id;
                } else {
                    sl_id = o.order_id;
                }
            }
        };
        for bucket in [
            &mut self.open_orders,
            &mut self.queued_open_orders,
            &mut self.queued_close_orders,
        ] {
            for o in bucket.iter_mut() {
                inc_one(o);
            }
        }
        for cmd in &mut self.in_flight_commands {
            if let VenueCommand::Submit { order, .. } = cmd {
                inc_one(order);
            }
        }
        for cmd in &mut self.pending_commands {
            if let VenueCommand::Submit { order, .. } = cmd {
                inc_one(order);
            }
        }
        for o in &modified {
            self.sync_archive(o, lightweight, false);
        }
        (sl_id, tp_id)
    }

    #[allow(clippy::too_many_arguments)]
    pub fn apply_fill_to_order(
        &mut self,
        order_id: u64,
        position_id: u64,
        bar_idx: i64,
        fill_time_ns: i64,
        qty: f64,
        exec_px: f64,
        pos_now_zero: bool,
        spec_vol_cap: bool,
        partial_reason: Option<String>,
        lightweight: bool,
    ) -> Option<OrderRs> {
        let mut found_bucket: Option<usize> = None;
        let mut found_pos: Option<usize> = None;
        for (bi, b) in [
            &self.open_orders,
            &self.queued_open_orders,
            &self.queued_close_orders,
        ]
        .iter()
        .enumerate()
        {
            if let Some(p) = b.iter().position(|o| o.order_id == order_id) {
                found_bucket = Some(bi);
                found_pos = Some(p);
                break;
            }
        }
        let (bi, pos) = (found_bucket?, found_pos?);
        let bucket = match bi {
            0 => &mut self.open_orders,
            1 => &mut self.queued_open_orders,
            _ => &mut self.queued_close_orders,
        };
        let o = &mut bucket[pos];
        let prev_filled = o.filled_qty;
        let new_filled = prev_filled + qty;
        o.avg_fill_price = if new_filled > 0.0 {
            (o.avg_fill_price * prev_filled + exec_px * qty) / new_filled
        } else {
            exec_px
        };
        o.filled_qty = new_filled;
        o.filled_bar = bar_idx;
        o.filled_time_ns = fill_time_ns;
        if o.position_id == 0 {
            o.position_id = position_id;
        }
        if let Some(r) = partial_reason {
            o.reason = r;
        }
        let is_complete = o.filled_qty >= o.qty - rel_tol(o.qty.max(o.filled_qty))
            || (o.reduce_only && pos_now_zero);
        let remove = if is_complete {
            o.status = OrderStatus::Filled;
            true
        } else {
            o.status = OrderStatus::PartiallyFilled;
            if o.order_type == OrderType::Market {
                if o.reason.is_empty() {
                    o.reason = if spec_vol_cap {
                        "volume_cap".to_string()
                    } else {
                        "insufficient_funds".to_string()
                    };
                }
                true
            } else {
                false
            }
        };
        let out = if remove {
            bucket.remove(pos)
        } else {
            o.clone()
        };
        self.sync_archive(&out, lightweight, remove);
        self.recompute_has_open_orders();
        Some(out)
    }

    pub fn convert_stop_limit_to_limit(&mut self, order_id: u64, lightweight: bool) -> bool {
        let snap = if let Some(o) = self.open_orders.iter_mut().find(|o| o.order_id == order_id) {
            if o.order_type == OrderType::StopLimit {
                o.order_type = OrderType::Limit;
                o.status = OrderStatus::Triggered;
                o.converted_from_stop_limit = true;
                o.rested_on_book = false;
                o.requires_trade_through = false;
                o.trade_through_ref_px = 0.0;
                Some(o.clone())
            } else {
                None
            }
        } else {
            None
        };
        if let Some(s) = snap {
            self.sync_archive(&s, lightweight, false);
            return true;
        }
        false
    }

    #[allow(clippy::too_many_arguments)]
    pub fn update_trailing_for_symbol(
        &mut self,
        sym_idx: usize,
        now_ns: i64,
        bid: f64,
        ask: f64,
        live_mark: f64,
        live_index: f64,
        basis_filter: Option<TriggerBasis>,
    ) {
        for o in &mut self.open_orders {
            if o.symbol_idx == sym_idx
                && o.order_type == OrderType::TrailingStop
                && o.activate_time_ns <= now_ns
                && basis_filter.map_or(true, |bf| o.trigger_basis == bf)
            {
                let ref_px = match o.trigger_basis {
                    TriggerBasis::Mark if live_mark.is_finite() && live_mark > 0.0 => live_mark,
                    TriggerBasis::Index if live_index.is_finite() && live_index > 0.0 => live_index,
                    _ => match o.side {
                        OrderSide::Sell => bid,
                        OrderSide::Buy => ask,
                    },
                };
                Self::update_trailing_order(o, ref_px);
            }
        }
    }

    /// Explicitly reset a newly spawned TrailingStop order's anchor and initial trigger price.
    pub fn reset_trailing_anchor(&mut self, order_id: u64, anchor_px: f64, lightweight: bool) {
        if !anchor_px.is_finite() || anchor_px <= 0.0 {
            return;
        }
        let mut updated = None;
        for o in &mut self.open_orders {
            if o.order_id == order_id && o.order_type == OrderType::TrailingStop {
                o.trail_anchor = 0.0;
                o.trigger_price = 0.0;
                Self::update_trailing_order(o, anchor_px);
                updated = Some(o.clone());
                break;
            }
        }
        if let Some(ref o) = updated {
            self.sync_archive(o, lightweight, false);
        }
    }

    /// Update an active/pending order's `oco_group` (used by atomic `modify_position`).
    pub fn set_order_oco_group(&mut self, order_id: u64, oco_group: u64, lightweight: bool) {
        let mut updated = None;
        for bucket in [
            &mut self.open_orders,
            &mut self.queued_open_orders,
            &mut self.queued_close_orders,
        ] {
            if let Some(o) = bucket.iter_mut().find(|o| o.order_id == order_id) {
                o.oco_group = oco_group;
                updated = Some(o.clone());
                break;
            }
        }
        if updated.is_none() {
            for cmd in self
                .in_flight_commands
                .iter_mut()
                .chain(self.pending_commands.iter_mut())
            {
                if let VenueCommand::Submit { order, .. } = cmd {
                    if order.order_id == order_id {
                        order.oco_group = oco_group;
                        updated = Some(order.clone());
                        break;
                    }
                }
            }
        }
        if let Some(ref o) = updated {
            self.sync_archive(o, lightweight, false);
        }
    }

    pub fn update_trailing_for_order(&mut self, order_id: u64, ref_px: f64) -> Option<OrderRs> {
        let o = self.open_orders.iter_mut().find(|o| o.order_id == order_id)?;
        Self::update_trailing_order(o, ref_px);
        Some(o.clone())
    }

    /// Causally ratchet eligible `TrailingStop` orders using ONLY the currently reached price
    /// (NEVER segment lookahead `end_px`!).
    pub fn update_trailing_at_point<F, P>(
        &mut self,
        include_sym: F,
        reached_price_for_order: P,
        now_ns_gate: Option<i64>,
    ) where
        F: Fn(usize) -> bool,
        P: Fn(&OrderRs) -> f64,
    {
        for o in &mut self.open_orders {
            if o.order_type != OrderType::TrailingStop || !include_sym(o.symbol_idx) {
                continue;
            }
            if let Some(now_ns) = now_ns_gate {
                if o.activate_time_ns > now_ns {
                    continue;
                }
            }
            let cur = reached_price_for_order(o);
            Self::update_trailing_order(o, cur);
        }
    }

    pub fn collect_open_order_ids_sorted(&self, pred: impl Fn(&OrderRs) -> bool) -> Vec<(bool, u64)> {
        let mut ids: Vec<(bool, u64)> = self
            .open_orders
            .iter()
            .filter(|o| pred(o))
            .map(|o| (!o.reduce_only, o.order_id))
            .collect();
        ids.sort_unstable();
        ids
    }

    pub fn collect_queued_candidates(
        &self,
        phase: u8,
        volume_caps: bool,
        spec_has_vol_cap: impl Fn(usize) -> bool,
        net_qty_for: impl Fn(usize) -> f64,
    ) -> Vec<(bool, u64)> {
        let mut candidates: Vec<(bool, u64)> = Vec::new();
        if phase == 1 {
            for o in &self.queued_open_orders {
                let pq = net_qty_for(o.symbol_idx);
                candidates.push((pq * o.side.sign() >= 0.0, o.order_id));
            }
        } else {
            for o in &self.queued_close_orders {
                let pq = net_qty_for(o.symbol_idx);
                candidates.push((pq * o.side.sign() >= 0.0, o.order_id));
            }
            if volume_caps {
                for o in &self.queued_open_orders {
                    if spec_has_vol_cap(o.symbol_idx) {
                        let pq = net_qty_for(o.symbol_idx);
                        candidates.push((pq * o.side.sign() >= 0.0, o.order_id));
                    }
                }
            }
        }
        candidates.sort_unstable();
        candidates
    }

    pub fn expire_matching_open_orders(
        &mut self,
        pred: impl Fn(&OrderRs) -> bool,
        reason: &str,
        lightweight: bool,
    ) -> Vec<OrderRs> {
        let ids: Vec<u64> = self
            .open_orders
            .iter()
            .filter(|o| pred(o))
            .map(|o| o.order_id)
            .collect();
        let mut expired = Vec::with_capacity(ids.len());
        for oid in ids {
            if let Some(o) = self.expire_order_now(oid, reason, lightweight) {
                expired.push(o);
            }
        }
        expired
    }

    pub fn adjust_orders_for_corporate_action(
        &mut self,
        sym_idx: usize,
        split_ratio: f64,
        pos_qty_for_order: impl Fn(&OrderRs) -> f64,
        spec: &InstrumentSpecRs,
        adj_px: impl Fn(f64) -> f64,
        lightweight: bool,
    ) -> Vec<OrderRs> {
        let mut to_cancel: Vec<(u64, String)> = Vec::new();
        let mut updated_orders: Vec<OrderRs> = Vec::new();
        let split_step = split_qty_step(spec);
        let adjust_one = |o: &mut OrderRs, to_cancel: &mut Vec<(u64, String)>, updated: &mut Vec<OrderRs>| {
            if o.symbol_idx != sym_idx {
                return;
            }
            if !matches!(
                o.status,
                OrderStatus::Pending
                    | OrderStatus::Open
                    | OrderStatus::Triggered
                    | OrderStatus::PartiallyFilled
            ) {
                return;
            }
            if o.limit_price > 0.0 {
                o.limit_price = adj_px(o.limit_price);
            }
            if o.trade_through_ref_px > 0.0 {
                o.trade_through_ref_px = adj_px(o.trade_through_ref_px);
            }
            if o.trigger_price > 0.0 {
                o.trigger_price = adj_px(o.trigger_price);
            }
            if o.stop_loss > 0.0 {
                o.stop_loss = adj_px(o.stop_loss);
            }
            if o.take_profit > 0.0 {
                o.take_profit = adj_px(o.take_profit);
            }
            if o.stop_limit_price > 0.0 {
                o.stop_limit_price = adj_px(o.stop_limit_price);
            }
            if o.trail_anchor > 0.0 {
                o.trail_anchor = adj_px(o.trail_anchor);
            }
            if o.trail_offset > 0.0
                && split_ratio != 1.0
                && split_ratio.is_finite()
                && split_ratio > 0.0
            {
                let scaled = o.trail_offset / split_ratio;
                o.trail_offset = if spec.price_tick > 0.0 {
                    mul_step((scaled / spec.price_tick).round_ties_even().max(1.0), spec.price_tick)
                } else {
                    scaled
                };
            }
            if split_ratio != 1.0 {
                let leg_pos_qty = pos_qty_for_order(o);
                let scaled_rem = o.remaining_qty() * split_ratio;
                if o.reduce_only {
                    let wrong_side = (leg_pos_qty > 0.0 && o.side != OrderSide::Sell)
                        || (leg_pos_qty < 0.0 && o.side != OrderSide::Buy);
                    if leg_pos_qty == 0.0 || wrong_side {
                        to_cancel.push((o.order_id, "corporate_action_position_zero".to_string()));
                        return;
                    }
                    let leg_abs = leg_pos_qty.abs();
                    let new_rem = if (scaled_rem - leg_abs).abs() <= rel_tol(leg_abs.max(scaled_rem)) {
                        leg_abs
                    } else {
                        floor_to_step(scaled_rem, split_step).min(leg_abs)
                    };
                    if new_rem <= 0.0 {
                        to_cancel.push((o.order_id, "corporate_action_zero_qty".to_string()));
                        return;
                    }
                    o.qty = o.filled_qty + new_rem;
                } else {
                    let (rounded, reason) =
                        round_qty(spec, scaled_rem, o.is_full_close, leg_pos_qty, o.side);
                    if rounded <= 0.0 {
                        to_cancel.push((
                            o.order_id,
                            format!("corporate_action_{}", reason.unwrap_or("invalid_qty")),
                        ));
                        return;
                    }
                    o.qty = o.filled_qty + rounded;
                }
            }
            updated.push(o.clone());
        };
        for bucket in [
            &mut self.open_orders,
            &mut self.queued_open_orders,
            &mut self.queued_close_orders,
        ] {
            for o in bucket.iter_mut() {
                adjust_one(o, &mut to_cancel, &mut updated_orders);
            }
        }
        for cmd in &mut self.in_flight_commands {
            if let VenueCommand::Submit { order, .. } = cmd {
                adjust_one(order, &mut to_cancel, &mut updated_orders);
            }
        }
        for o in &updated_orders {
            self.sync_archive(o, lightweight, false);
        }
        let mut cancelled = Vec::with_capacity(to_cancel.len());
        for (oid, reason) in to_cancel {
            if let Some(c) = self.cancel_order_now(oid, &reason, lightweight) {
                cancelled.push(c);
            }
        }
        cancelled
    }

    pub fn protective_orders_snapshot(&self) -> Vec<OrderRs> {
        self.open_orders
            .iter()
            .filter(|o| {
                !o.status.is_terminal()
                    && o.reduce_only
                    && o.is_strategy_risk_order
                    && (o.parent_id != 0 || o.position_id != 0)
            })
            .cloned()
            .collect()
    }

    pub fn restore_protective_orders(
        &mut self,
        orders: Vec<OrderRs>,
        next_order_id: u64,
        next_fill_id: u64,
        next_oco_id: u64,
        lightweight: bool,
    ) {
        let mut max_oid = next_order_id;
        let mut max_oco = next_oco_id;
        for o in orders {
            max_oid = max_oid.max(o.order_id.saturating_add(1));
            if o.oco_group > 0 {
                max_oco = max_oco.max(o.oco_group.saturating_add(1));
            }
            if !self.open_orders.iter().any(|x| x.order_id == o.order_id) {
                self.sync_archive(&o, lightweight, false);
                self.open_orders.push(o);
            }
        }
        self.next_order_id = self.next_order_id.max(max_oid);
        self.next_fill_id = self.next_fill_id.max(next_fill_id);
        self.next_oco_id = self.next_oco_id.max(max_oco);
        self.recompute_has_open_orders();
    }

    /// Archive remaining open orders as UNFILLED_AT_END without mutating live `open_orders`
    /// (preserving live protective SL/TP orders for `snapshot_state()`).
    pub fn archive_remaining_open_orders(&mut self, lightweight: bool) {
        let remaining: Vec<OrderRs> = self
            .open_orders
            .iter()
            .chain(self.queued_open_orders.iter())
            .chain(self.queued_close_orders.iter())
            .filter_map(|o| {
                if matches!(
                    o.status,
                    OrderStatus::Open | OrderStatus::Triggered | OrderStatus::Pending
                ) {
                    let mut archived = o.clone();
                    archived.status = OrderStatus::UnfilledAtEnd;
                    Some(archived)
                } else {
                    None
                }
            })
            .collect();
        for o in remaining {
            self.sync_archive(&o, lightweight, true);
        }
    }

    #[inline]
    pub fn next_oco_group(&mut self) -> u64 {
        let g = self.next_oco_id;
        self.next_oco_id += 1;
        g
    }

    #[inline]
    pub fn alloc_order_id(&mut self) -> u64 {
        let id = self.next_order_id;
        self.next_order_id += 1;
        id
    }

    #[inline]
    pub fn alloc_fill_id(&mut self) -> u64 {
        let id = self.next_fill_id;
        self.next_fill_id += 1;
        id
    }

    #[inline]
    pub fn alloc_cmd_seq(&mut self) -> u64 {
        let s = self.next_cmd_seq;
        self.next_cmd_seq += 1;
        s
    }

    #[inline]
    pub fn recompute_has_open_orders(&mut self) {
        self.has_open_orders = !self.open_orders.is_empty()
            || !self.queued_open_orders.is_empty()
            || !self.queued_close_orders.is_empty()
            || !self.in_flight_commands.is_empty()
            || !self.pending_commands.is_empty();
    }

    /// Return all currently visible open/pending orders (including ones queued in the SAME callback!).
    pub fn visible_open_orders(&self, symbol_idx: Option<usize>) -> Vec<OrderRs> {
        let mut out = Vec::new();
        let mut cancelled_pending: Vec<u64> = Vec::new();
        for cmd in &self.pending_commands {
            if let VenueCommand::Cancel { order_id, .. } = cmd {
                cancelled_pending.push(*order_id);
            }
        }
        let mut push_if = |o: &OrderRs| {
            if o.status.is_terminal() || cancelled_pending.contains(&o.order_id) {
                return;
            }
            if symbol_idx.map_or(true, |s| o.symbol_idx == s) {
                out.push(o.clone());
            }
        };
        for o in &self.open_orders {
            push_if(o);
        }
        for o in &self.queued_open_orders {
            push_if(o);
        }
        for o in &self.queued_close_orders {
            push_if(o);
        }
        for cmd in &self.in_flight_commands {
            if let VenueCommand::Submit { order, .. } = cmd {
                push_if(order);
            }
        }
        for cmd in &self.pending_commands {
            if let VenueCommand::Submit { order, .. } = cmd {
                push_if(order);
            }
        }
        out
    }

    /// Queue a submit command during a callback (pre-allocated `order_id` immediately visible!).
    pub fn enqueue_submit(&mut self, order: OrderRs, effective_time_ns: i64) {
        let seq = self.alloc_cmd_seq();
        self.pending_commands.push(VenueCommand::Submit {
            order,
            effective_time_ns,
            seq,
        });
        self.has_open_orders = true;
    }

    /// Queue a modify command during a callback. Returns true if target order exists & is non-terminal.
    #[allow(clippy::too_many_arguments)]
    pub fn enqueue_modify(
        &mut self,
        order_id: u64,
        qty: Option<f64>,
        limit_price: Option<f64>,
        trigger_price: Option<f64>,
        stop_loss: Option<f64>,
        take_profit: Option<f64>,
        trail_offset: Option<f64>,
        trail_pct: Option<f64>,
        effective_time_ns: i64,
    ) -> bool {
        if !self.order_is_active_or_pending(order_id) {
            return false;
        }
        let seq = self.alloc_cmd_seq();
        self.pending_commands.push(VenueCommand::Modify {
            order_id,
            qty,
            limit_price,
            trigger_price,
            stop_loss,
            take_profit,
            trail_offset,
            trail_pct,
            effective_time_ns,
            seq,
        });
        true
    }

    /// Queue a cancel command during a callback.
    /// If the order was JUST submitted in the SAME callback (still in `pending_commands`), cancels
    /// immediately on drain (before venue activation) so it never fills even with `latency_ns > 0`!
    pub fn enqueue_cancel(&mut self, order_id: u64, reason: String, now_ns: i64, latency_ns: i64) -> bool {
        if !self.order_is_active_or_pending(order_id) {
            return false;
        }
        // Check if submitted in the same callback (not yet sent to venue)
        let in_same_cb = self.pending_commands.iter().any(|c| {
            matches!(c, VenueCommand::Submit { order, .. } if order.order_id == order_id)
        });
        let eff_ns = if in_same_cb {
            now_ns
        } else {
            now_ns.saturating_add(latency_ns)
        };
        let seq = self.alloc_cmd_seq();
        self.pending_commands.push(VenueCommand::Cancel {
            order_id,
            reason,
            effective_time_ns: eff_ns,
            seq,
        });
        true
    }

    pub fn order_is_active_or_pending(&self, order_id: u64) -> bool {
        for o in self
            .open_orders
            .iter()
            .chain(self.queued_open_orders.iter())
            .chain(self.queued_close_orders.iter())
        {
            if o.order_id == order_id && !o.status.is_terminal() {
                return true;
            }
        }
        for c in self
            .in_flight_commands
            .iter()
            .chain(self.pending_commands.iter())
        {
            if let VenueCommand::Submit { order, .. } = c {
                if order.order_id == order_id && !order.status.is_terminal() {
                    return true;
                }
            }
        }
        false
    }

    /// O(1) archive / terminal streaming sync via `order_index`.
    ///
    /// When `streaming_orders` is enabled, any order reaching a final state (`is_final` or
    /// `order.status.is_terminal()`) is evicted in O(1) from `all_orders` and pushed to
    /// `terminal_outbox` for immediate Parquet streaming!
    pub fn sync_archive(&mut self, order: &OrderRs, lightweight: bool, is_final: bool) {
        self.order_state_dirty = true;
        if lightweight {
            if is_final || order.status.is_terminal() {
                self.record_lightweight_terminal(order);
            }
            return;
        }
        if self.streaming_orders && (is_final || order.status.is_terminal()) {
            self.record_lightweight_terminal(order);
            if let Some(idx) = self.order_index.remove(&order.order_id) {
                self.all_orders.swap_remove(idx);
                if idx < self.all_orders.len() {
                    let swapped_id = self.all_orders[idx].order_id;
                    self.order_index.insert(swapped_id, idx);
                }
            }
            self.terminal_outbox.push(order.clone());
            return;
        }
        if let Some(&idx) = self.order_index.get(&order.order_id) {
            self.all_orders[idx] = order.clone();
        } else {
            let idx = self.all_orders.len();
            self.all_orders.push(order.clone());
            self.order_index.insert(order.order_id, idx);
        }
    }

    /// Admit an order directly into the appropriate active book.
    pub fn admit_order_direct(
        &mut self,
        mut order: OrderRs,
        bar_mode: bool,
        allow_close_queue: bool,
        lightweight: bool,
        live_bid: Option<f64>,
        live_ask: Option<f64>,
    ) -> VenueEvent {
        // Post-only crossing guard, pure-tick IOC non-crossing immediate expiry & resting classification
        if order.order_type == OrderType::Limit {
            let crosses = match order.side {
                OrderSide::Buy => live_ask.map_or(false, |ask| {
                    ask > 0.0 && order.limit_price >= ask - rel_tol(order.limit_price.max(ask))
                }),
                OrderSide::Sell => live_bid.map_or(false, |bid| {
                    bid > 0.0 && order.limit_price <= bid + rel_tol(order.limit_price.max(bid))
                }),
            };
            if order.post_only && crosses {
                order.status = OrderStatus::Rejected;
                order.reason = "post_only_would_cross".to_string();
                self.sync_archive(&order, lightweight, true);
                self.recompute_has_open_orders();
                return VenueEvent::OrderRejected(order);
            }
            let has_quote = match order.side {
                OrderSide::Buy => live_ask.map_or(false, |ask| ask > 0.0),
                OrderSide::Sell => live_bid.map_or(false, |bid| bid > 0.0),
            };
            if !bar_mode && !allow_close_queue && order.tif == TimeInForce::Ioc && has_quote && !crosses {
                order.status = OrderStatus::Expired;
                order.reason = "ioc_expired".to_string();
                self.sync_archive(&order, lightweight, true);
                self.recompute_has_open_orders();
                return VenueEvent::OrderStatusLegacy(order);
            }
            order.rested_on_book =
                has_quote && !crosses && (allow_close_queue || order.tif != TimeInForce::Ioc);
        }

        // Seed trailing stop anchor & initial trigger if live price available
        if order.order_type == OrderType::TrailingStop && order.trail_anchor <= 0.0 {
            let ref_px = match order.side {
                OrderSide::Sell => live_bid.or(live_ask).unwrap_or(0.0),
                OrderSide::Buy => live_ask.or(live_bid).unwrap_or(0.0),
            };
            if ref_px > 0.0 && ref_px.is_finite() {
                Self::update_trailing_order(&mut order, ref_px);
            }
        }

        order.status = OrderStatus::Open;
        order.accepted_notified = true;
        self.sync_archive(&order, lightweight, false);

        let ret_clone = order.clone();
        if order.order_type == OrderType::Market
            && (bar_mode || (allow_close_queue && order.fill_on_close))
        {
            if order.fill_on_close {
                self.queued_close_orders.push(order);
            } else {
                self.queued_open_orders.push(order);
            }
        } else {
            self.open_orders.push(order);
        }
        self.has_open_orders = true;
        VenueEvent::OrderAccepted(ret_clone)
    }

    /// Ratchet a TrailingStop order's `trail_anchor` and `trigger_price` monotonically.
    #[inline]
    pub fn update_trailing_order(order: &mut OrderRs, ref_px: f64) {
        if order.order_type != OrderType::TrailingStop || !ref_px.is_finite() || ref_px <= 0.0 {
            return;
        }
        match order.side {
            OrderSide::Sell => {
                // Protecting a long: track peak bid/high, trigger trails below peak
                if order.trail_anchor <= 0.0 || ref_px > order.trail_anchor {
                    order.trail_anchor = ref_px;
                }
                let cand = if order.trail_offset > 0.0 {
                    order.trail_anchor - order.trail_offset
                } else if order.trail_pct > 0.0 {
                    order.trail_anchor * (1.0 - order.trail_pct)
                } else {
                    return;
                };
                if order.trigger_price <= 0.0 || cand > order.trigger_price {
                    order.trigger_price = cand;
                }
            }
            OrderSide::Buy => {
                // Protecting a short: track trough ask/low, trigger trails above trough
                if order.trail_anchor <= 0.0 || ref_px < order.trail_anchor {
                    order.trail_anchor = ref_px;
                }
                let cand = if order.trail_offset > 0.0 {
                    order.trail_anchor + order.trail_offset
                } else if order.trail_pct > 0.0 {
                    order.trail_anchor * (1.0 + order.trail_pct)
                } else {
                    return;
                };
                if order.trigger_price <= 0.0 || cand < order.trigger_price {
                    order.trigger_price = cand;
                }
            }
        }
    }

    /// Cancel an order across open, queued, or in-flight books immediately.
    pub fn cancel_order_now(
        &mut self,
        order_id: u64,
        reason: &str,
        lightweight: bool,
    ) -> Option<OrderRs> {
        // 1. Check active books
        for b_idx in 0..3 {
            let found = {
                let bucket = match b_idx {
                    0 => &mut self.open_orders,
                    1 => &mut self.queued_open_orders,
                    _ => &mut self.queued_close_orders,
                };
                bucket
                    .iter()
                    .position(|o| o.order_id == order_id)
                    .map(|pos| bucket.remove(pos))
            };
            if let Some(mut o) = found {
                if o.status.is_terminal() {
                    return None;
                }
                o.status = OrderStatus::Cancelled;
                o.reason = reason.to_string();
                self.sync_archive(&o, lightweight, true);
                self.recompute_has_open_orders();
                return Some(o);
            }
        }
        // 2. Check in-flight submit commands
        if let Some(pos) = self.in_flight_commands.iter().position(|c| {
            matches!(c, VenueCommand::Submit { order, .. } if order.order_id == order_id)
        }) {
            if let VenueCommand::Submit { mut order, .. } = self.in_flight_commands.remove(pos) {
                order.status = OrderStatus::Cancelled;
                order.reason = reason.to_string();
                self.sync_archive(&order, lightweight, true);
                self.recompute_has_open_orders();
                return Some(order);
            }
        }
        None
    }

    /// Modify an order across active or in-flight books with full price/qty/`round_qty`/`volume_max` validation.
    #[allow(clippy::too_many_arguments)]
    pub fn modify_order_now(
        &mut self,
        order_id: u64,
        qty: Option<f64>,
        limit_price: Option<f64>,
        trigger_price: Option<f64>,
        stop_loss: Option<f64>,
        take_profit: Option<f64>,
        trail_offset: Option<f64>,
        trail_pct: Option<f64>,
        spec: &InstrumentSpecRs,
        current_pos_qty: f64,
        lightweight: bool,
        live_bid: Option<f64>,
        live_ask: Option<f64>,
    ) -> Option<VenueEvent> {
        // Atomic validate-and-apply on a candidate copy so invalid modifies never mutate live orders.
        let try_apply = |o: &mut OrderRs| -> bool {
            if let Some(q) = qty {
                if !q.is_finite() || q <= 0.0 || q <= o.filled_qty + rel_tol(o.filled_qty) {
                    return false;
                }
                if !o.is_liquidation && !o.is_delisting_exit {
                    if o.filled_qty <= 0.0 {
                        let (rounded, _) =
                            round_qty(spec, q, o.is_full_close, current_pos_qty, o.side);
                        if rounded <= 0.0 {
                            return false;
                        }
                        o.qty = rounded;
                    } else {
                        let req_rem = q - o.filled_qty;
                        let (rounded_rem, _) =
                            round_qty(spec, req_rem, o.is_full_close, current_pos_qty, o.side);
                        if rounded_rem <= 0.0 {
                            return false;
                        }
                        let mut new_total = o.filled_qty + rounded_rem;
                        if spec.market == crate::types::MarketKind::Mt5Cfd
                            && spec.volume_max > 0.0
                            && !o.is_full_close
                            && new_total > spec.volume_max + rel_tol(spec.volume_max)
                        {
                            let max_rem = spec.volume_max - o.filled_qty;
                            let (capped_rem, _) =
                                round_qty(spec, max_rem, false, current_pos_qty, o.side);
                            if capped_rem <= 0.0 {
                                return false;
                            }
                            new_total = o.filled_qty + capped_rem;
                        }
                        if new_total <= o.filled_qty + rel_tol(o.filled_qty) {
                            return false;
                        }
                        o.qty = new_total;
                    }
                } else {
                    o.qty = q;
                }
            }
            if let Some(lp) = limit_price {
                if !lp.is_finite() || lp <= 0.0 {
                    return false;
                }
                o.limit_price = lp;
            }
            if let Some(tp) = trigger_price {
                if !tp.is_finite() || tp <= 0.0 {
                    return false;
                }
                o.trigger_price = tp;
            }
            if let Some(sl) = stop_loss {
                if !sl.is_finite() || sl < 0.0 {
                    return false;
                }
                o.stop_loss = sl;
            }
            if let Some(tkp) = take_profit {
                if !tkp.is_finite() || tkp < 0.0 {
                    return false;
                }
                o.take_profit = tkp;
            }
            if let Some(to) = trail_offset {
                if !to.is_finite() || to < 0.0 {
                    return false;
                }
                o.trail_offset = to;
                if to > 0.0 && trail_pct.is_none() {
                    o.trail_pct = 0.0;
                }
            }
            if let Some(tpct) = trail_pct {
                if !tpct.is_finite() || tpct < 0.0 || (o.side == OrderSide::Sell && tpct >= 1.0) {
                    return false;
                }
                o.trail_pct = tpct;
                if tpct > 0.0 && trail_offset.is_none() {
                    o.trail_offset = 0.0;
                }
            }
            if validate_order_prices(
                o.order_type,
                o.side,
                o.limit_price,
                o.trigger_price,
                o.stop_loss,
                o.take_profit,
                o.stop_limit_price,
                o.trail_offset,
                o.trail_pct,
            )
            .is_err()
            {
                return false;
            }
            if o.order_type == OrderType::TrailingStop
                && (trail_offset.is_some() || trail_pct.is_some())
                && trigger_price.is_none()
            {
                if o.trail_anchor <= 0.0 {
                    let seed = match o.side {
                        OrderSide::Sell => live_bid,
                        OrderSide::Buy => live_ask,
                    };
                    if let Some(px) = seed {
                        if px.is_finite() && px > 0.0 {
                            o.trail_anchor = px;
                        }
                    }
                }
                if o.trail_anchor > 0.0 {
                    let recomputed = match o.side {
                        OrderSide::Sell => {
                            if o.trail_offset > 0.0 {
                                Some(o.trail_anchor - o.trail_offset)
                            } else if o.trail_pct > 0.0 {
                                Some(o.trail_anchor * (1.0 - o.trail_pct))
                            } else {
                                None
                            }
                        }
                        OrderSide::Buy => {
                            if o.trail_offset > 0.0 {
                                Some(o.trail_anchor + o.trail_offset)
                            } else if o.trail_pct > 0.0 {
                                Some(o.trail_anchor * (1.0 + o.trail_pct))
                            } else {
                                None
                            }
                        }
                    };
                    match recomputed {
                        Some(trig) if trig.is_finite() && trig > 0.0 => {
                            o.trigger_price = trig;
                        }
                        _ => return false,
                    }
                }
            }
            true
        };

        for b_idx in 0..3 {
            enum ModAction {
                None,
                Terminal,
                Invalid,
                Rejected(OrderRs),
                Modified(OrderRs),
            }
            let action = {
                let bucket = match b_idx {
                    0 => &mut self.open_orders,
                    1 => &mut self.queued_open_orders,
                    _ => &mut self.queued_close_orders,
                };
                if let Some(pos) = bucket.iter().position(|o| o.order_id == order_id) {
                    if bucket[pos].status.is_terminal() {
                        ModAction::Terminal
                    } else {
                        let mut cand = bucket[pos].clone();
                        if !try_apply(&mut cand) {
                            ModAction::Invalid
                        } else if cand.order_type == OrderType::Limit {
                            let crosses = match cand.side {
                                OrderSide::Buy => live_ask.map_or(false, |ask| {
                                    ask > 0.0
                                        && cand.limit_price
                                            >= ask - rel_tol(cand.limit_price.max(ask))
                                }),
                                OrderSide::Sell => live_bid.map_or(false, |bid| {
                                    bid > 0.0
                                        && cand.limit_price
                                            <= bid + rel_tol(cand.limit_price.max(bid))
                                }),
                            };
                            let has_quote = match cand.side {
                                OrderSide::Buy => live_ask.map_or(false, |ask| ask > 0.0),
                                OrderSide::Sell => live_bid.map_or(false, |bid| bid > 0.0),
                            };
                            if cand.post_only && crosses {
                                let mut rej = bucket.remove(pos);
                                rej.status = OrderStatus::Rejected;
                                rej.reason = "post_only_would_cross".to_string();
                                ModAction::Rejected(rej)
                            } else {
                                if limit_price.is_some() {
                                    if crosses {
                                        cand.rested_on_book = false;
                                        cand.requires_trade_through = false;
                                        cand.trade_through_ref_px = 0.0;
                                    } else if has_quote {
                                        cand.rested_on_book = true;
                                        cand.requires_trade_through = false;
                                        cand.trade_through_ref_px = 0.0;
                                    }
                                }
                                bucket[pos] = cand.clone();
                                ModAction::Modified(cand)
                            }
                        } else {
                            bucket[pos] = cand.clone();
                            ModAction::Modified(cand)
                        }
                    }
                } else {
                    ModAction::None
                }
            };
            match action {
                ModAction::None => {}
                ModAction::Terminal | ModAction::Invalid => return None,
                ModAction::Rejected(rej) => {
                    self.sync_archive(&rej, lightweight, true);
                    self.recompute_has_open_orders();
                    return Some(VenueEvent::OrderRejected(rej));
                }
                ModAction::Modified(cand) => {
                    self.sync_archive(&cand, lightweight, false);
                    return Some(VenueEvent::OrderModified(cand));
                }
            }
        }
        for cmd in &mut self.in_flight_commands {
            if let VenueCommand::Submit { order, .. } = cmd {
                if order.order_id == order_id {
                    let mut cand = order.clone();
                    if !try_apply(&mut cand) {
                        return None;
                    }
                    *order = cand.clone();
                    self.sync_archive(&cand, lightweight, false);
                    return Some(VenueEvent::OrderModified(cand));
                }
            }
        }
        None
    }

    pub fn expire_order_now(&mut self, order_id: u64, reason: &str, lightweight: bool) -> Option<OrderRs> {
        if let Some(pos) = self.open_orders.iter().position(|o| o.order_id == order_id) {
            let mut o = self.open_orders.remove(pos);
            if o.status.is_terminal() {
                return None;
            }
            o.status = OrderStatus::Expired;
            o.reason = reason.to_string();
            self.sync_archive(&o, lightweight, true);
            self.recompute_has_open_orders();
            return Some(o);
        }
        None
    }

    pub fn reject_order_now(&mut self, order_id: u64, reason: &str, lightweight: bool) -> Option<OrderRs> {
        for b_idx in 0..3 {
            let found = {
                let bucket = match b_idx {
                    0 => &mut self.open_orders,
                    1 => &mut self.queued_open_orders,
                    _ => &mut self.queued_close_orders,
                };
                bucket
                    .iter()
                    .position(|o| o.order_id == order_id)
                    .map(|pos| bucket.remove(pos))
            };
            if let Some(mut o) = found {
                o.status = if o.filled_qty > 0.0 {
                    OrderStatus::PartiallyFilled
                } else {
                    OrderStatus::Rejected
                };
                o.reason = reason.to_string();
                self.sync_archive(&o, lightweight, true);
                self.recompute_has_open_orders();
                return Some(o);
            }
        }
        None
    }

    /// Single source of truth for cancelling matching non-terminal orders across ALL books
    /// (`open_orders`, `queued_open_orders`, `queued_close_orders`, `in_flight_commands`, `pending_commands`).
    fn cancel_matching_across_books(
        &mut self,
        should_cancel: impl Fn(&OrderRs) -> bool,
        reason: &str,
        lightweight: bool,
    ) -> Vec<OrderRs> {
        let mut cancelled = Vec::new();
        for bucket in [
            &mut self.open_orders,
            &mut self.queued_open_orders,
            &mut self.queued_close_orders,
        ] {
            let mut kept = Vec::with_capacity(bucket.len());
            for mut o in bucket.drain(..) {
                if should_cancel(&o) && !o.status.is_terminal() {
                    o.status = OrderStatus::Cancelled;
                    o.reason = reason.to_string();
                    cancelled.push(o);
                } else {
                    kept.push(o);
                }
            }
            *bucket = kept;
        }
        let mut kept_if = Vec::with_capacity(self.in_flight_commands.len());
        for cmd in self.in_flight_commands.drain(..) {
            match cmd {
                VenueCommand::Submit { mut order, .. }
                    if should_cancel(&order) && !order.status.is_terminal() =>
                {
                    order.status = OrderStatus::Cancelled;
                    order.reason = reason.to_string();
                    cancelled.push(order);
                }
                other => kept_if.push(other),
            }
        }
        self.in_flight_commands = kept_if;
        let mut kept_pend = Vec::with_capacity(self.pending_commands.len());
        for cmd in self.pending_commands.drain(..) {
            match cmd {
                VenueCommand::Submit { mut order, .. }
                    if should_cancel(&order) && !order.status.is_terminal() =>
                {
                    order.status = OrderStatus::Cancelled;
                    order.reason = reason.to_string();
                    cancelled.push(order);
                }
                other => kept_pend.push(other),
            }
        }
        self.pending_commands = kept_pend;

        if !cancelled.is_empty() {
            let cancelled_ids: Vec<u64> = cancelled.iter().map(|o| o.order_id).collect();
            self.in_flight_commands.retain(|c| match c {
                VenueCommand::Modify { order_id, .. } | VenueCommand::Cancel { order_id, .. } => {
                    !cancelled_ids.contains(order_id)
                }
                VenueCommand::Submit { .. } => true,
            });
        }
        for o in &cancelled {
            self.sync_archive(o, lightweight, true);
        }
        self.recompute_has_open_orders();
        cancelled
    }

    /// Cancel all orders (optionally filtered by `symbol_idx` or preserving attached SL/TP risk orders).
    pub fn cancel_all_now(
        &mut self,
        symbol_idx: Option<usize>,
        reason: &str,
        preserve_attached_protective: bool,
        lightweight: bool,
    ) -> Vec<OrderRs> {
        self.cancel_matching_across_books(
            |o| {
                if let Some(s) = symbol_idx {
                    if o.symbol_idx != s {
                        return false;
                    }
                }
                if preserve_attached_protective
                    && o.reduce_only
                    && o.is_strategy_risk_order
                    && (o.parent_id != 0 || o.position_id != 0)
                {
                    return false;
                }
                true
            },
            reason,
            lightweight,
        )
    }

    pub fn cancel_oco_siblings(&mut self, filled_order_id: u64, oco_group: u64, lightweight: bool) -> Vec<OrderRs> {
        if oco_group == 0 {
            return Vec::new();
        }
        self.cancel_matching_across_books(
            |o| o.order_id != filled_order_id && o.oco_group == oco_group,
            "oco_sibling_filled",
            lightweight,
        )
    }

    /// Cancel protective bracket children bound to a closed position (by `position_id` in TICKET/DUAL_SIDE,
    /// or by `symbol_idx` in NET mode), scanning open, queued, and in-flight books.
    pub fn cancel_attached_for_closed_position(
        &mut self,
        symbol_idx: usize,
        position_id: u64,
        triggering_order_id: u64,
        by_position_id: bool,
        lightweight: bool,
    ) -> Vec<OrderRs> {
        self.cancel_matching_across_books(
            |o| {
                let matches_pos = if by_position_id {
                    o.position_id != 0 && o.position_id == position_id
                } else {
                    o.symbol_idx == symbol_idx
                        && (o.parent_id != 0 || (o.is_strategy_risk_order && o.reduce_only))
                        && (o.position_id == 0 || o.position_id == position_id)
                };
                matches_pos && o.order_id != triggering_order_id
            },
            "position_closed",
            lightweight,
        )
    }

    /// Drain `pending_commands`: commands already due (`<= now_ns`) are executed immediately;
    /// future-delayed commands (`> now_ns`) are placed into `in_flight_commands`.
    /// Note: if a `Submit` and `Cancel` for the same `order_id` are BOTH in `pending_commands`
    /// (same callback!), the order is immediately cancelled without ever entering the active book!
    #[allow(clippy::too_many_arguments)]
    pub fn drain_pending_commands(
        &mut self,
        now_ns: i64,
        bar_mode: bool,
        allow_close_queue: bool,
        lightweight: bool,
        live_bids: &[f64],
        live_asks: &[f64],
        specs: &[InstrumentSpecRs],
        pos_qty_for_order: impl Fn(&OrderRs) -> f64,
    ) -> Vec<VenueEvent> {
        if self.pending_commands.is_empty() {
            return Vec::new();
        }
        let mut cmds: Vec<VenueCommand> = self.pending_commands.drain(..).collect();

        // Detect same-callback Submit + Cancel cancellation pairs
        let mut same_cb_cancelled: HashMap<u64, String> = HashMap::new();
        for c in &cmds {
            if let VenueCommand::Cancel {
                order_id, reason, ..
            } = c
            {
                let submitted_here = cmds.iter().any(|x| {
                    matches!(x, VenueCommand::Submit { order, .. } if order.order_id == *order_id)
                });
                if submitted_here {
                    same_cb_cancelled.insert(*order_id, reason.clone());
                }
            }
        }

        let mut events = Vec::new();
        for cmd in cmds.drain(..) {
            match cmd {
                VenueCommand::Submit { mut order, effective_time_ns, seq } => {
                    if let Some(reason) = same_cb_cancelled.get(&order.order_id) {
                        order.status = OrderStatus::Cancelled;
                        order.reason = reason.clone();
                        self.sync_archive(&order, lightweight, true);
                        events.push(VenueEvent::OrderCancelled(order));
                        continue;
                    }
                    if effective_time_ns <= now_ns {
                        let s = order.symbol_idx;
                        let bid = live_bids.get(s).copied().filter(|v| v.is_finite() && *v > 0.0);
                        let ask = live_asks.get(s).copied().filter(|v| v.is_finite() && *v > 0.0);
                        events.push(self.admit_order_direct(
                            order,
                            bar_mode,
                            allow_close_queue,
                            lightweight,
                            bid,
                            ask,
                        ));
                    } else {
                        self.sync_archive(&order, lightweight, false);
                        self.in_flight_commands.push(VenueCommand::Submit {
                            order,
                            effective_time_ns,
                            seq,
                        });
                    }
                }
                VenueCommand::Cancel { order_id, reason, effective_time_ns, seq } => {
                    if same_cb_cancelled.contains_key(&order_id) {
                        continue; // already emitted OrderCancelled above
                    }
                    if effective_time_ns <= now_ns {
                        if let Some(o) = self.cancel_order_now(order_id, &reason, lightweight) {
                            events.push(VenueEvent::OrderCancelled(o));
                        }
                    } else {
                        self.in_flight_commands.push(VenueCommand::Cancel {
                            order_id,
                            reason,
                            effective_time_ns,
                            seq,
                        });
                    }
                }
                VenueCommand::Modify {
                    order_id,
                    qty,
                    limit_price,
                    trigger_price,
                    stop_loss,
                    take_profit,
                    trail_offset,
                    trail_pct,
                    effective_time_ns,
                    seq,
                } => {
                    if same_cb_cancelled.contains_key(&order_id) {
                        continue;
                    }
                    if effective_time_ns <= now_ns {
                        let target_snap = self
                            .find_active_order(order_id)
                            .or_else(|| {
                                self.in_flight_commands.iter().find_map(|c| match c {
                                    VenueCommand::Submit { order, .. }
                                        if order.order_id == order_id =>
                                    {
                                        Some(order)
                                    }
                                    _ => None,
                                })
                            })
                            .cloned();
                        if let Some(ord) = target_snap {
                            let s = ord.symbol_idx;
                            let bid = live_bids.get(s).copied().filter(|v| v.is_finite() && *v > 0.0);
                            let ask = live_asks.get(s).copied().filter(|v| v.is_finite() && *v > 0.0);
                            let pos_q = pos_qty_for_order(&ord);
                            if let Some(ev) = self.modify_order_now(
                                order_id,
                                qty,
                                limit_price,
                                trigger_price,
                                stop_loss,
                                take_profit,
                                trail_offset,
                                trail_pct,
                                &specs[s],
                                pos_q,
                                lightweight,
                                bid,
                                ask,
                            ) {
                                events.push(ev);
                            }
                        }
                    } else {
                        self.in_flight_commands.push(VenueCommand::Modify {
                            order_id,
                            qty,
                            limit_price,
                            trigger_price,
                            stop_loss,
                            take_profit,
                            trail_offset,
                            trail_pct,
                            effective_time_ns,
                            seq,
                        });
                    }
                }
            }
        }
        self.recompute_has_open_orders();
        events
    }

    /// Process all `in_flight_commands` whose `effective_time_ns <= now_ns` (optionally scoped to one symbol).
    #[allow(clippy::too_many_arguments)]
    pub fn process_due_in_flight(
        &mut self,
        now_ns: i64,
        bar_mode: bool,
        allow_close_queue: bool,
        lightweight: bool,
        live_bids: &[f64],
        live_asks: &[f64],
        specs: &[InstrumentSpecRs],
        sym_filter: Option<usize>,
        pos_qty_for_order: impl Fn(&OrderRs) -> f64,
    ) -> Vec<VenueEvent> {
        if self.in_flight_commands.is_empty() {
            return Vec::new();
        }
        let mut sym_by_id: HashMap<u64, usize> = HashMap::new();
        if sym_filter.is_some() {
            for o in self
                .open_orders
                .iter()
                .chain(self.queued_open_orders.iter())
                .chain(self.queued_close_orders.iter())
            {
                sym_by_id.insert(o.order_id, o.symbol_idx);
            }
            for cmd in &self.in_flight_commands {
                if let VenueCommand::Submit { order, .. } = cmd {
                    sym_by_id.insert(order.order_id, order.symbol_idx);
                }
            }
        }
        let mut due = Vec::new();
        let mut later = Vec::new();
        for cmd in self.in_flight_commands.drain(..) {
            let matches_sym = match sym_filter {
                None => true,
                Some(target_s) => match &cmd {
                    VenueCommand::Submit { order, .. } => order.symbol_idx == target_s,
                    VenueCommand::Cancel { order_id, .. }
                    | VenueCommand::Modify { order_id, .. } => {
                        sym_by_id.get(order_id).copied() == Some(target_s)
                    }
                },
            };
            if matches_sym && cmd.effective_time_ns() <= now_ns {
                due.push(cmd);
            } else {
                later.push(cmd);
            }
        }
        self.in_flight_commands = later;
        if due.is_empty() {
            return Vec::new();
        }
        due.sort_by_key(|c| (c.effective_time_ns(), c.kind_rank(), c.seq()));

        let mut events = Vec::new();
        for cmd in due {
            match cmd {
                VenueCommand::Submit { order, .. } => {
                    let s = order.symbol_idx;
                    let bid = live_bids.get(s).copied().filter(|v| v.is_finite() && *v > 0.0);
                    let ask = live_asks.get(s).copied().filter(|v| v.is_finite() && *v > 0.0);
                    events.push(self.admit_order_direct(
                        order,
                        bar_mode,
                        allow_close_queue,
                        lightweight,
                        bid,
                        ask,
                    ));
                }
                VenueCommand::Cancel { order_id, reason, .. } => {
                    if let Some(o) = self.cancel_order_now(order_id, &reason, lightweight) {
                        events.push(VenueEvent::OrderCancelled(o));
                    }
                }
                VenueCommand::Modify {
                    order_id,
                    qty,
                    limit_price,
                    trigger_price,
                    stop_loss,
                    take_profit,
                    trail_offset,
                    trail_pct,
                    ..
                } => {
                    let target_snap = self
                        .find_active_order(order_id)
                        .or_else(|| {
                            self.in_flight_commands.iter().find_map(|c| match c {
                                VenueCommand::Submit { order, .. }
                                    if order.order_id == order_id =>
                                {
                                    Some(order)
                                }
                                _ => None,
                            })
                        })
                        .cloned();
                    if let Some(ord) = target_snap {
                        let s = ord.symbol_idx;
                        let bid = live_bids.get(s).copied().filter(|v| v.is_finite() && *v > 0.0);
                        let ask = live_asks.get(s).copied().filter(|v| v.is_finite() && *v > 0.0);
                        let pos_q = pos_qty_for_order(&ord);
                        if let Some(ev) = self.modify_order_now(
                            order_id,
                            qty,
                            limit_price,
                            trigger_price,
                            stop_loss,
                            take_profit,
                            trail_offset,
                            trail_pct,
                            &specs[s],
                            pos_q,
                            lightweight,
                            bid,
                            ask,
                        ) {
                            events.push(ev);
                        }
                    }
                }
            }
        }
        self.recompute_has_open_orders();
        events
    }

    /// Build a fresh `OrderRs` from a canonical `OrderRequest`.
    pub fn make_order_from_request(
        order_id: u64,
        symbol: String,
        req: &OrderRequest,
        created_bar: i64,
        active_bar: i64,
        created_time_ns: i64,
        activate_time_ns: i64,
    ) -> OrderRs {
        OrderRs {
            order_id,
            symbol_idx: req.symbol_idx,
            symbol,
            side: req.side,
            position_side: req.position_side,
            position_id: req.position_id,
            order_type: req.order_type,
            qty: req.qty,
            filled_qty: 0.0,
            limit_price: req.limit_price,
            trigger_price: req.trigger_price,
            trail_offset: req.trail_offset,
            trail_pct: req.trail_pct,
            trail_anchor: 0.0,
            post_only: req.post_only,
            tif: req.tif,
            reduce_only: req.reduce_only,
            trigger_basis: req.trigger_basis,
            status: OrderStatus::Open,
            created_bar,
            active_bar,
            created_time_ns,
            activate_time_ns,
            filled_bar: -1,
            filled_time_ns: 0,
            avg_fill_price: 0.0,
            tag: req.tag.clone(),
            reason: String::new(),
            oco_group: req.oco_group,
            parent_id: req.parent_id,
            stop_loss: req.stop_loss,
            take_profit: req.take_profit,
            stop_limit_price: req.stop_limit_price,
            stop_trigger_basis: req.stop_trigger_basis,
            is_strategy_risk_order: req.is_strategy_risk_order,
            fill_on_close: req.fill_on_close,
            is_full_close: req.is_full_close,
            is_delisting_exit: req.is_delisting_exit,
            is_liquidation: req.is_liquidation,
            converted_from_stop_limit: false,
            accepted_notified: false,
            rested_on_book: false,
            requires_trade_through: false,
            trade_through_ref_px: 0.0,
        }
    }
}

impl Default for SimulatedVenue {
    fn default() -> Self {
        Self::new()
    }
}
