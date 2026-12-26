//! Fixed-capacity O(1) per-symbol rolling ring buffer for `ctx.history` in streaming/tick/live modes.
use std::collections::VecDeque;

/// Single observation stored inside `RollingHistoryBuffer`.
#[derive(Clone, Copy, Debug, Default)]
pub struct HistorySample {
    pub ts_ns: i64,
    pub open: f64,
    pub high: f64,
    pub low: f64,
    pub close: f64,
    pub volume: f64,
    pub turnover: f64,
    pub bid: f64,
    pub ask: f64,
}

/// Fixed-capacity O(1) per-symbol rolling ring buffer for `ctx.history` in streaming/tick/live modes.
pub struct RollingHistoryBuffer {
    capacity: usize,
    buffers: Vec<VecDeque<HistorySample>>,
}

impl RollingHistoryBuffer {
    pub fn new(n_symbols: usize, capacity: usize) -> Self {
        let cap = capacity.max(1);
        let mut buffers = Vec::with_capacity(n_symbols);
        for _ in 0..n_symbols {
            // Lazy allocation: bar-mode runs never push into RollingHistoryBuffer
            buffers.push(VecDeque::new());
        }
        Self {
            capacity: cap,
            buffers,
        }
    }

    pub fn push(&mut self, symbol_idx: usize, sample: HistorySample) {
        if symbol_idx >= self.buffers.len() {
            self.buffers.resize_with(symbol_idx + 1, VecDeque::new);
        }
        let buf = &mut self.buffers[symbol_idx];
        if buf.len() == self.capacity {
            buf.pop_front();
        }
        buf.push_back(sample);
    }

    pub fn len(&self, symbol_idx: usize) -> usize {
        self.buffers.get(symbol_idx).map_or(0, VecDeque::len)
    }

    pub fn is_empty(&self, symbol_idx: usize) -> bool {
        self.len(symbol_idx) == 0
    }

    pub fn closes(&self, symbol_idx: usize, n: usize) -> Vec<f64> {
        self.extract(symbol_idx, n, |s| s.close)
    }

    pub fn opens(&self, symbol_idx: usize, n: usize) -> Vec<f64> {
        self.extract(symbol_idx, n, |s| s.open)
    }

    pub fn highs(&self, symbol_idx: usize, n: usize) -> Vec<f64> {
        self.extract(symbol_idx, n, |s| s.high)
    }

    pub fn lows(&self, symbol_idx: usize, n: usize) -> Vec<f64> {
        self.extract(symbol_idx, n, |s| s.low)
    }

    pub fn volumes(&self, symbol_idx: usize, n: usize) -> Vec<f64> {
        self.extract(symbol_idx, n, |s| s.volume)
    }

    pub fn bids(&self, symbol_idx: usize, n: usize) -> Vec<f64> {
        self.extract(symbol_idx, n, |s| s.bid)
    }

    pub fn asks(&self, symbol_idx: usize, n: usize) -> Vec<f64> {
        self.extract(symbol_idx, n, |s| s.ask)
    }

    fn extract<F: Fn(&HistorySample) -> f64>(&self, symbol_idx: usize, n: usize, f: F) -> Vec<f64> {
        let Some(buf) = self.buffers.get(symbol_idx) else {
            return Vec::new();
        };
        if n == 0 || buf.is_empty() {
            return Vec::new();
        }
        let take = n.min(buf.len());
        let start = buf.len() - take;
        buf.iter().skip(start).map(f).collect()
    }
}
