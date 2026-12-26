//! Sparse tick-to-bar aggregator: never emits flat zero-volume bars on empty intervals.

#[derive(Clone, Debug)]
pub struct AggregatedBar {
    pub symbol_idx: usize,
    pub open_time_ns: i64,
    pub close_time_ns: i64,
    pub open: f64,
    pub high: f64,
    pub low: f64,
    pub close: f64,
    pub volume: f64,
    pub buy_volume: f64,
    pub sell_volume: f64,
    pub mean_spread: f64,
    pub tick_count: u64,
}

#[derive(Clone, Debug)]
struct ActiveBar {
    open_time_ns: i64,
    close_time_ns: i64,
    open: f64,
    high: f64,
    low: f64,
    close: f64,
    volume: f64,
    buy_volume: f64,
    sell_volume: f64,
    spread_sum: f64,
    tick_count: u64,
}

impl ActiveBar {
    fn to_aggregated(&self, symbol_idx: usize) -> AggregatedBar {
        AggregatedBar {
            symbol_idx,
            open_time_ns: self.open_time_ns,
            close_time_ns: self.close_time_ns,
            open: self.open,
            high: self.high,
            low: self.low,
            close: self.close,
            volume: self.volume,
            buy_volume: self.buy_volume,
            sell_volume: self.sell_volume,
            mean_spread: if self.tick_count > 0 {
                self.spread_sum / self.tick_count as f64
            } else {
                0.0
            },
            tick_count: self.tick_count,
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum QuotePriceBasis {
    Mid,
    Bid,
    Ask,
}

/// Sparse tick-to-bar aggregator: never emits flat zero-volume bars on empty intervals.
pub struct BarAggregator {
    pub interval_ns: i64,
    pub price_basis: QuotePriceBasis,
    active: Vec<Option<ActiveBar>>,
}

impl BarAggregator {
    pub fn new(n_symbols: usize, interval_ns: i64, price_basis: QuotePriceBasis) -> Self {
        assert!(interval_ns > 0, "interval_ns must be positive");
        Self {
            interval_ns,
            price_basis,
            active: vec![None; n_symbols],
        }
    }

    #[inline]
    fn bucket_open(&self, ts_ns: i64) -> i64 {
        ts_ns.div_euclid(self.interval_ns) * self.interval_ns
    }

    /// Feed a quote tick. Returns `Some(completed_bar)` if the tick crossed into a new bar bucket.
    pub fn on_quote(
        &mut self,
        symbol_idx: usize,
        ts_ns: i64,
        bid: f64,
        ask: f64,
        size: f64,
    ) -> Option<AggregatedBar> {
        if symbol_idx >= self.active.len() {
            self.active.resize(symbol_idx + 1, None);
        }
        let price = match self.price_basis {
            QuotePriceBasis::Mid => 0.5 * (bid + ask),
            QuotePriceBasis::Bid => bid,
            QuotePriceBasis::Ask => ask,
        };
        let spread = (ask - bid).max(0.0);
        let bucket = self.bucket_open(ts_ns);
        self.push_sample(symbol_idx, bucket, price, size, 0.0, 0.0, spread)
    }

    /// Feed a trade tick. Returns `Some(completed_bar)` if the tick crossed into a new bar bucket.
    pub fn on_trade(
        &mut self,
        symbol_idx: usize,
        ts_ns: i64,
        price: f64,
        size: f64,
        side: i8,
    ) -> Option<AggregatedBar> {
        if symbol_idx >= self.active.len() {
            self.active.resize(symbol_idx + 1, None);
        }
        let bucket = self.bucket_open(ts_ns);
        let buy_v = if side > 0 { size } else { 0.0 };
        let sell_v = if side < 0 { size } else { 0.0 };
        self.push_sample(symbol_idx, bucket, price, size, buy_v, sell_v, 0.0)
    }

    #[allow(clippy::too_many_arguments)]
    fn push_sample(
        &mut self,
        symbol_idx: usize,
        bucket_open_ns: i64,
        price: f64,
        volume: f64,
        buy_vol: f64,
        sell_vol: f64,
        spread: f64,
    ) -> Option<AggregatedBar> {
        let mut completed = None;
        if let Some(cur) = self.active[symbol_idx].as_mut() {
            if bucket_open_ns > cur.open_time_ns {
                completed = Some(cur.to_aggregated(symbol_idx));
                *cur = ActiveBar {
                    open_time_ns: bucket_open_ns,
                    close_time_ns: bucket_open_ns + self.interval_ns,
                    open: price,
                    high: price,
                    low: price,
                    close: price,
                    volume,
                    buy_volume: buy_vol,
                    sell_volume: sell_vol,
                    spread_sum: spread,
                    tick_count: 1,
                };
            } else {
                if price > cur.high {
                    cur.high = price;
                }
                if price < cur.low {
                    cur.low = price;
                }
                cur.close = price;
                cur.volume += volume;
                cur.buy_volume += buy_vol;
                cur.sell_volume += sell_vol;
                cur.spread_sum += spread;
                cur.tick_count += 1;
            }
        } else {
            self.active[symbol_idx] = Some(ActiveBar {
                open_time_ns: bucket_open_ns,
                close_time_ns: bucket_open_ns + self.interval_ns,
                open: price,
                high: price,
                low: price,
                close: price,
                volume,
                buy_volume: buy_vol,
                sell_volume: sell_vol,
                spread_sum: spread,
                tick_count: 1,
            });
        }
        completed
    }

    /// Flush any bars whose `close_time_ns <= now_ns` (strict post-close emission).
    pub fn flush_closed(&mut self, now_ns: i64) -> Vec<AggregatedBar> {
        let mut out = Vec::new();
        for (sym_idx, slot) in self.active.iter_mut().enumerate() {
            if slot.as_ref().is_some_and(|cur| cur.close_time_ns <= now_ns) {
                if let Some(cur) = slot.take() {
                    out.push(cur.to_aggregated(sym_idx));
                }
            }
        }
        out
    }

    /// Flush all remaining active bars at end-of-stream.
    pub fn flush_all(&mut self) -> Vec<AggregatedBar> {
        let mut out = Vec::new();
        for (sym_idx, slot) in self.active.iter_mut().enumerate() {
            if let Some(cur) = slot.take() {
                out.push(cur.to_aggregated(sym_idx));
            }
        }
        out
    }
}
