//! O(1) causal streaming indicator engine shared by backtest & live execution.
use std::collections::{HashMap, VecDeque};

const STREAM_RESYNC_STRIDE: u64 = 4_096;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum PriceField {
    Open,
    High,
    Low,
    Close,
    Volume,
    Turnover,
}

#[derive(Clone, Debug)]
struct SmaState {
    window: usize,
    buf: VecDeque<f64>,
    sum: f64,
    updates: u64,
    val: f64,
}

impl SmaState {
    fn new(window: usize) -> Self {
        Self {
            window,
            buf: VecDeque::with_capacity(window),
            sum: 0.0,
            updates: 0,
            val: f64::NAN,
        }
    }

    fn update(&mut self, close: f64) -> f64 {
        if !close.is_finite() {
            return self.val;
        }
        if self.buf.len() == self.window {
            if let Some(old) = self.buf.pop_front() {
                self.sum -= old;
            }
        }
        self.buf.push_back(close);
        self.sum += close;
        self.updates += 1;
        if self.buf.len() == self.window {
            if self.updates % STREAM_RESYNC_STRIDE == 0 {
                self.sum = self.buf.iter().sum();
            }
            self.val = self.sum / self.window as f64;
        }
        self.val
    }
}

#[derive(Clone, Debug)]
struct EmaState {
    window: usize,
    alpha: f64,
    seen: usize,
    val: f64,
}

impl EmaState {
    fn new(window: usize) -> Self {
        Self {
            window,
            alpha: 2.0 / (window as f64 + 1.0),
            seen: 0,
            val: f64::NAN,
        }
    }

    fn update(&mut self, close: f64) -> f64 {
        if !close.is_finite() {
            return self.current();
        }
        self.seen += 1;
        if !self.val.is_finite() {
            self.val = close;
        } else {
            self.val = self.alpha * close + (1.0 - self.alpha) * self.val;
        }
        self.current()
    }

    fn current(&self) -> f64 {
        if self.seen >= self.window {
            self.val
        } else {
            f64::NAN
        }
    }
}

#[derive(Clone, Debug)]
struct WmaState {
    window: usize,
    buf: VecDeque<f64>,
    sum: f64,
    wsum: f64,
    updates: u64,
    val: f64,
}

impl WmaState {
    fn new(window: usize) -> Self {
        Self {
            window,
            buf: VecDeque::with_capacity(window),
            sum: 0.0,
            wsum: 0.0,
            updates: 0,
            val: f64::NAN,
        }
    }

    fn update(&mut self, close: f64) -> f64 {
        if !close.is_finite() {
            return self.val;
        }
        let w = self.window as f64;
        if self.buf.len() == self.window {
            let prev_sum = self.sum;
            let old = self.buf.pop_front().unwrap_or(0.0);
            self.buf.push_back(close);
            self.wsum = self.wsum - prev_sum + w * close;
            self.sum = prev_sum - old + close;
        } else {
            self.buf.push_back(close);
            self.sum += close;
            self.wsum += (self.buf.len() as f64) * close;
        }
        self.updates += 1;
        if self.buf.len() == self.window {
            if self.updates % STREAM_RESYNC_STRIDE == 0 {
                self.sum = self.buf.iter().sum();
                self.wsum = self
                    .buf
                    .iter()
                    .enumerate()
                    .map(|(i, &x)| ((i + 1) as f64) * x)
                    .sum();
            }
            let denom = 0.5 * w * (w + 1.0);
            self.val = self.wsum / denom;
        }
        self.val
    }
}

#[derive(Clone, Debug)]
struct SlopeState {
    window: usize,
    buf: VecDeque<f64>,
    anchor: f64,
    sum_d: f64,
    wsum_d: f64,
    updates: u64,
    val: f64,
}

impl SlopeState {
    fn new(window: usize) -> Self {
        Self {
            window,
            buf: VecDeque::with_capacity(window),
            anchor: 0.0,
            sum_d: 0.0,
            wsum_d: 0.0,
            updates: 0,
            val: f64::NAN,
        }
    }

    fn update(&mut self, close: f64) -> f64 {
        if self.window < 2 || !close.is_finite() {
            return self.val;
        }
        if self.buf.is_empty() {
            self.anchor = close;
            self.sum_d = 0.0;
            self.wsum_d = 0.0;
        }
        let w = self.window as f64;
        let d_new = close - self.anchor;
        if self.buf.len() == self.window {
            let prev_sum_d = self.sum_d;
            let old = self.buf.pop_front().unwrap_or(self.anchor);
            let d_old = old - self.anchor;
            self.buf.push_back(close);
            self.wsum_d = self.wsum_d - prev_sum_d + w * d_new;
            self.sum_d = prev_sum_d - d_old + d_new;
        } else {
            self.buf.push_back(close);
            self.sum_d += d_new;
            self.wsum_d += (self.buf.len() as f64) * d_new;
        }
        self.updates += 1;
        if self.buf.len() == self.window {
            if self.updates % STREAM_RESYNC_STRIDE == 0 {
                let exact_mu = self.buf.iter().sum::<f64>() / w;
                self.anchor = exact_mu;
                self.sum_d = 0.0;
                self.wsum_d = self
                    .buf
                    .iter()
                    .enumerate()
                    .map(|(i, &x)| ((i + 1) as f64) * (x - exact_mu))
                    .sum();
            }
            let denom = w * (w * w - 1.0) / 12.0;
            self.val = (self.wsum_d - 0.5 * (w + 1.0) * self.sum_d) / denom;
        }
        self.val
    }
}

#[derive(Clone, Debug)]
struct AtrState {
    window: usize,
    prev_close: f64,
    tr_buf: VecDeque<f64>,
    tr_sum: f64,
    updates: u64,
    val: f64,
}

impl AtrState {
    fn new(window: usize) -> Self {
        Self {
            window,
            prev_close: f64::NAN,
            tr_buf: VecDeque::with_capacity(window),
            tr_sum: 0.0,
            updates: 0,
            val: f64::NAN,
        }
    }

    fn update(&mut self, high: f64, low: f64, close: f64) -> f64 {
        if !(high.is_finite() && low.is_finite() && close.is_finite()) {
            return self.val;
        }
        let tr = if self.prev_close.is_finite() {
            (high - low)
                .max((high - self.prev_close).abs())
                .max((low - self.prev_close).abs())
        } else {
            high - low
        };
        self.prev_close = close;
        if self.tr_buf.len() == self.window {
            if let Some(old) = self.tr_buf.pop_front() {
                self.tr_sum -= old;
            }
        }
        self.tr_buf.push_back(tr);
        self.tr_sum += tr;
        self.updates += 1;
        if self.tr_buf.len() == self.window {
            if self.updates % STREAM_RESYNC_STRIDE == 0 {
                self.tr_sum = self.tr_buf.iter().sum();
            }
            self.val = self.tr_sum.max(0.0) / self.window as f64;
        }
        self.val
    }
}

#[derive(Clone, Debug)]
struct AdxState {
    window: usize,
    prev_high: f64,
    prev_low: f64,
    prev_close: f64,
    seen_diffs: usize,
    sm_tr: f64,
    sm_p: f64,
    sm_m: f64,
    dx_count: usize,
    dx_sum: f64,
    val: f64,
}

impl AdxState {
    fn new(window: usize) -> Self {
        Self {
            window,
            prev_high: f64::NAN,
            prev_low: f64::NAN,
            prev_close: f64::NAN,
            seen_diffs: 0,
            sm_tr: 0.0,
            sm_p: 0.0,
            sm_m: 0.0,
            dx_count: 0,
            dx_sum: 0.0,
            val: f64::NAN,
        }
    }

    fn update(&mut self, high: f64, low: f64, close: f64) -> f64 {
        if self.window < 2 || !(high.is_finite() && low.is_finite() && close.is_finite()) {
            return self.val;
        }
        if self.prev_close.is_finite() {
            let up_move = high - self.prev_high;
            let dn_move = self.prev_low - low;
            let plus_dm = if up_move > dn_move && up_move > 0.0 {
                up_move
            } else {
                0.0
            };
            let minus_dm = if dn_move > up_move && dn_move > 0.0 {
                dn_move
            } else {
                0.0
            };
            let tr = (high - low)
                .max((high - self.prev_close).abs())
                .max((low - self.prev_close).abs());
            self.seen_diffs += 1;
            let w = self.window as f64;
            if self.seen_diffs <= self.window {
                self.sm_tr += tr;
                self.sm_p += plus_dm;
                self.sm_m += minus_dm;
            }
            if self.seen_diffs >= self.window {
                if self.seen_diffs > self.window {
                    self.sm_tr = self.sm_tr - self.sm_tr / w + tr;
                    self.sm_p = self.sm_p - self.sm_p / w + plus_dm;
                    self.sm_m = self.sm_m - self.sm_m / w + minus_dm;
                }
                let pdi = if self.sm_tr > 0.0 {
                    100.0 * self.sm_p / self.sm_tr
                } else {
                    0.0
                };
                let mdi = if self.sm_tr > 0.0 {
                    100.0 * self.sm_m / self.sm_tr
                } else {
                    0.0
                };
                let denom = pdi + mdi;
                let dx = if denom > 0.0 {
                    100.0 * (pdi - mdi).abs() / denom
                } else {
                    0.0
                };
                self.dx_count += 1;
                if self.dx_count < self.window {
                    self.dx_sum += dx;
                } else if self.dx_count == self.window {
                    self.dx_sum += dx;
                    self.val = self.dx_sum / w;
                } else {
                    self.val = (self.val * (w - 1.0) + dx) / w;
                }
            }
        }
        self.prev_high = high;
        self.prev_low = low;
        self.prev_close = close;
        self.val
    }
}

#[derive(Clone, Debug)]
struct CciState {
    window: usize,
    buf: VecDeque<f64>,
    sum: f64,
    updates: u64,
    val: f64,
}

impl CciState {
    fn new(window: usize) -> Self {
        Self {
            window,
            buf: VecDeque::with_capacity(window),
            sum: 0.0,
            updates: 0,
            val: f64::NAN,
        }
    }

    fn update(&mut self, high: f64, low: f64, close: f64) -> f64 {
        if self.window < 2 || !(high.is_finite() && low.is_finite() && close.is_finite()) {
            return self.val;
        }
        let tp = (high + low + close) / 3.0;
        if self.buf.len() == self.window {
            if let Some(old) = self.buf.pop_front() {
                self.sum -= old;
            }
        }
        self.buf.push_back(tp);
        self.sum += tp;
        self.updates += 1;
        if self.buf.len() == self.window {
            let w = self.window as f64;
            if self.updates % STREAM_RESYNC_STRIDE == 0 {
                self.sum = self.buf.iter().sum();
            }
            let mu = self.sum / w;
            let mad = self.buf.iter().map(|&x| (x - mu).abs()).sum::<f64>() / w;
            self.val = if mad > 0.0 {
                (tp - mu) / (0.015 * mad)
            } else {
                0.0
            };
        }
        self.val
    }
}

#[derive(Clone, Debug)]
struct VolatilityState {
    window: usize,
    prev_close: f64,
    buf: VecDeque<f64>,
    anchor: f64,
    sum: f64,
    sum_sq: f64,
    updates: u64,
    val: f64,
}

impl VolatilityState {
    fn new(window: usize) -> Self {
        Self {
            window,
            prev_close: f64::NAN,
            buf: VecDeque::with_capacity(window),
            anchor: 0.0,
            sum: 0.0,
            sum_sq: 0.0,
            updates: 0,
            val: f64::NAN,
        }
    }

    fn update(&mut self, close: f64) -> f64 {
        if self.window < 2 || !(close.is_finite() && close > 0.0) {
            return self.val;
        }
        if self.prev_close.is_finite() {
            let ret = close / self.prev_close - 1.0;
            if self.buf.is_empty() {
                self.anchor = ret;
                self.sum = 0.0;
                self.sum_sq = 0.0;
            }
            if self.buf.len() == self.window {
                if let Some(old) = self.buf.pop_front() {
                    let d_old = old - self.anchor;
                    self.sum -= d_old;
                    self.sum_sq -= d_old * d_old;
                }
            }
            self.buf.push_back(ret);
            let d_new = ret - self.anchor;
            self.sum += d_new;
            self.sum_sq += d_new * d_new;
            self.updates += 1;
            if self.buf.len() == self.window {
                let w = self.window as f64;
                let mean_d = self.sum / w;
                let mut ss = self.sum_sq - w * mean_d * mean_d;
                if self.updates % STREAM_RESYNC_STRIDE == 0
                    || self.sum_sq < 0.0
                    || ss < 0.0
                    || (self.sum_sq > 0.0 && ss <= 1e-10 * self.sum_sq)
                {
                    let exact_mu = self.buf.iter().sum::<f64>() / w;
                    let exact_sq = self
                        .buf
                        .iter()
                        .map(|&x| {
                            let d = x - exact_mu;
                            d * d
                        })
                        .sum::<f64>();
                    self.anchor = exact_mu;
                    self.sum = 0.0;
                    self.sum_sq = exact_sq;
                    ss = exact_sq;
                }
                self.val = (ss / (w - 1.0)).max(0.0).sqrt();
            }
        }
        self.prev_close = close;
        self.val
    }
}

#[derive(Clone, Debug)]
struct RsiState {
    window: usize,
    prev_close: f64,
    seen_deltas: usize,
    init_gain: f64,
    init_loss: f64,
    avg_gain: f64,
    avg_loss: f64,
    val: f64,
}

impl RsiState {
    fn new(window: usize) -> Self {
        Self {
            window,
            prev_close: f64::NAN,
            seen_deltas: 0,
            init_gain: 0.0,
            init_loss: 0.0,
            avg_gain: 0.0,
            avg_loss: 0.0,
            val: f64::NAN,
        }
    }

    fn update(&mut self, close: f64) -> f64 {
        if !close.is_finite() {
            return self.val;
        }
        if self.prev_close.is_finite() {
            let d = close - self.prev_close;
            let gain = d.max(0.0);
            let loss = (-d).max(0.0);
            self.seen_deltas += 1;
            if self.seen_deltas < self.window {
                self.init_gain += gain;
                self.init_loss += loss;
            } else if self.seen_deltas == self.window {
                self.init_gain += gain;
                self.init_loss += loss;
                self.avg_gain = self.init_gain / self.window as f64;
                self.avg_loss = self.init_loss / self.window as f64;
                self.val = Self::compute_rsi(self.avg_gain, self.avg_loss);
            } else {
                let w = self.window as f64;
                self.avg_gain = (self.avg_gain * (w - 1.0) + gain) / w;
                self.avg_loss = (self.avg_loss * (w - 1.0) + loss) / w;
                self.val = Self::compute_rsi(self.avg_gain, self.avg_loss);
            }
        }
        self.prev_close = close;
        self.val
    }

    #[inline]
    fn compute_rsi(avg_gain: f64, avg_loss: f64) -> f64 {
        if avg_gain == 0.0 && avg_loss == 0.0 {
            50.0
        } else if avg_loss == 0.0 {
            100.0
        } else {
            100.0 - 100.0 / (1.0 + avg_gain / avg_loss)
        }
    }
}

#[derive(Clone, Debug)]
struct RocState {
    window: usize,
    buf: VecDeque<f64>,
    val: f64,
}

impl RocState {
    fn new(window: usize) -> Self {
        Self {
            window,
            buf: VecDeque::with_capacity(window + 1),
            val: f64::NAN,
        }
    }

    fn update(&mut self, close: f64) -> f64 {
        if !(close.is_finite() && close > 0.0) {
            return self.val;
        }
        if self.buf.len() == self.window + 1 {
            self.buf.pop_front();
        }
        self.buf.push_back(close);
        if self.buf.len() == self.window + 1 {
            let old = self.buf[0];
            self.val = close / old - 1.0;
        }
        self.val
    }
}

#[derive(Clone, Debug)]
struct DonchianState {
    window: usize,
    is_high: bool,
    mono: VecDeque<(u64, f64)>,
    seq: u64,
    seen: usize,
    val: f64,
}

impl DonchianState {
    fn new(window: usize, is_high: bool) -> Self {
        Self {
            window,
            is_high,
            mono: VecDeque::with_capacity(window),
            seq: 0,
            seen: 0,
            val: f64::NAN,
        }
    }

    fn update(&mut self, high: f64, low: f64) -> f64 {
        let x = if self.is_high { high } else { low };
        if !x.is_finite() {
            return self.val;
        }
        let idx = self.seq;
        self.seq += 1;
        if self.seen < self.window {
            self.seen += 1;
        }
        let win_u64 = self.window as u64;
        while let Some(&(front_idx, _)) = self.mono.front() {
            if idx >= win_u64 && front_idx <= idx - win_u64 {
                self.mono.pop_front();
            } else {
                break;
            }
        }
        if self.is_high {
            while let Some(&(_, back_v)) = self.mono.back() {
                if back_v <= x {
                    self.mono.pop_back();
                } else {
                    break;
                }
            }
        } else {
            while let Some(&(_, back_v)) = self.mono.back() {
                if back_v >= x {
                    self.mono.pop_back();
                } else {
                    break;
                }
            }
        }
        self.mono.push_back((idx, x));
        if self.seen == self.window {
            self.val = self.mono.front().map_or(f64::NAN, |&(_, v)| v);
        }
        self.val
    }
}

/// Shared rolling mean/variance tracker used by Bollinger Bands and Z-Score.
#[derive(Clone, Debug)]
struct RollingMoments {
    window: usize,
    buf: VecDeque<f64>,
    anchor: f64,
    sum: f64,
    sum_sq: f64,
    updates: u64,
}

impl RollingMoments {
    fn new(window: usize) -> Self {
        Self {
            window,
            buf: VecDeque::with_capacity(window),
            anchor: 0.0,
            sum: 0.0,
            sum_sq: 0.0,
            updates: 0,
        }
    }

    fn push(&mut self, x: f64) -> Option<(f64, f64)> {
        if self.buf.is_empty() {
            self.anchor = x;
            self.sum = 0.0;
            self.sum_sq = 0.0;
        }
        if self.buf.len() == self.window {
            if let Some(old) = self.buf.pop_front() {
                let d_old = old - self.anchor;
                self.sum -= d_old;
                self.sum_sq -= d_old * d_old;
            }
        }
        self.buf.push_back(x);
        let d_new = x - self.anchor;
        self.sum += d_new;
        self.sum_sq += d_new * d_new;
        self.updates += 1;
        if self.buf.len() != self.window {
            return None;
        }
        let w = self.window as f64;
        let mean_d = self.sum / w;
        let mut mu = self.anchor + mean_d;
        let mut var = self.sum_sq / w - mean_d * mean_d;
        if self.updates % STREAM_RESYNC_STRIDE == 0
            || self.sum_sq < 0.0
            || var < 0.0
            || (self.sum_sq > 0.0 && var <= 1e-10 * (self.sum_sq / w))
        {
            let exact_mu = self.buf.iter().sum::<f64>() / w;
            let exact_sq = self
                .buf
                .iter()
                .map(|v| {
                    let d = v - exact_mu;
                    d * d
                })
                .sum::<f64>();
            self.anchor = exact_mu;
            self.sum = 0.0;
            self.sum_sq = exact_sq;
            mu = exact_mu;
            var = exact_sq / w;
        }
        Some((mu, var.max(0.0).sqrt()))
    }
}

#[derive(Clone, Debug)]
struct BollingerState {
    num_std: f64,
    band: i8, // 0 = mid, +1 = upper, -1 = lower
    moments: RollingMoments,
    val: f64,
}

impl BollingerState {
    fn new(window: usize, num_std: f64, band: i8) -> Self {
        Self {
            num_std,
            band,
            moments: RollingMoments::new(window),
            val: f64::NAN,
        }
    }

    fn update(&mut self, close: f64) -> f64 {
        if !close.is_finite() {
            return self.val;
        }
        if let Some((mu, std)) = self.moments.push(close) {
            self.val = mu + (self.band as f64) * self.num_std * std;
        }
        self.val
    }
}

#[derive(Clone, Debug)]
struct ZScoreState {
    moments: RollingMoments,
    val: f64,
}

impl ZScoreState {
    fn new(window: usize) -> Self {
        Self {
            moments: RollingMoments::new(window),
            val: f64::NAN,
        }
    }

    fn update(&mut self, close: f64) -> f64 {
        if !close.is_finite() {
            return self.val;
        }
        if let Some((mu, std)) = self.moments.push(close) {
            self.val = if std > 0.0 {
                (close - mu) / std
            } else {
                f64::NAN
            };
        }
        self.val
    }
}

#[derive(Clone, Debug)]
struct ObvState {
    prev_close: f64,
    acc: f64,
    val: f64,
}

impl ObvState {
    fn new() -> Self {
        Self {
            prev_close: f64::NAN,
            acc: 0.0,
            val: f64::NAN,
        }
    }

    fn update(&mut self, close: f64, volume: f64) -> f64 {
        if !(close.is_finite() && volume.is_finite()) {
            return self.val;
        }
        if self.prev_close.is_finite() {
            if close > self.prev_close {
                self.acc += volume;
            } else if close < self.prev_close {
                self.acc -= volume;
            }
        }
        self.prev_close = close;
        self.val = self.acc;
        self.val
    }
}

#[derive(Clone, Debug)]
struct MacdState {
    fast: usize,
    slow: usize,
    signal: usize,
    mode: u8, // 0 = macd, 1 = signal, 2 = hist
    fast_seen: usize,
    fast_val: f64,
    slow_seen: usize,
    slow_val: f64,
    sig_seen: usize,
    sig_val: f64,
    val: f64,
}

impl MacdState {
    fn new(fast: usize, slow: usize, signal: usize, mode: u8) -> Self {
        Self {
            fast: fast.max(1),
            slow: slow.max(1),
            signal: signal.max(1),
            mode,
            fast_seen: 0,
            fast_val: f64::NAN,
            slow_seen: 0,
            slow_val: f64::NAN,
            sig_seen: 0,
            sig_val: f64::NAN,
            val: f64::NAN,
        }
    }

    fn update(&mut self, close: f64) -> f64 {
        if !close.is_finite() {
            return self.val;
        }
        let af = 2.0 / (self.fast as f64 + 1.0);
        let as_ = 2.0 / (self.slow as f64 + 1.0);
        let asig = 2.0 / (self.signal as f64 + 1.0);
        self.fast_seen += 1;
        self.fast_val = if self.fast_val.is_finite() {
            af * close + (1.0 - af) * self.fast_val
        } else {
            close
        };
        self.slow_seen += 1;
        self.slow_val = if self.slow_val.is_finite() {
            as_ * close + (1.0 - as_) * self.slow_val
        } else {
            close
        };
        if self.fast_seen >= self.fast && self.slow_seen >= self.slow {
            let macd_line = self.fast_val - self.slow_val;
            if self.mode == 0 {
                self.val = macd_line;
            } else {
                self.sig_seen += 1;
                self.sig_val = if self.sig_val.is_finite() {
                    asig * macd_line + (1.0 - asig) * self.sig_val
                } else {
                    macd_line
                };
                if self.sig_seen >= self.signal {
                    self.val = if self.mode == 1 {
                        self.sig_val
                    } else {
                        macd_line - self.sig_val
                    };
                }
            }
        }
        self.val
    }
}

#[derive(Clone, Debug)]
enum IndicatorState {
    Sma(SmaState),
    Ema(EmaState),
    Wma(WmaState),
    Slope(SlopeState),
    Atr(AtrState),
    Adx(AdxState),
    Cci(CciState),
    Volatility(VolatilityState),
    Rsi(RsiState),
    Roc(RocState),
    Donchian(DonchianState),
    Bollinger(BollingerState),
    ZScore(ZScoreState),
    Obv(ObvState),
    Macd(MacdState),
}

impl IndicatorState {
    fn new(
        kind: &str,
        window: usize,
        fast: usize,
        slow: usize,
        signal: usize,
        num_std: f64,
    ) -> Result<Self, String> {
        let w = window.max(1);
        match kind.trim().to_ascii_lowercase().as_str() {
            "sma" | "volume_sma" | "turnover_sma" => Ok(Self::Sma(SmaState::new(w))),
            "ema" => Ok(Self::Ema(EmaState::new(w))),
            "wma" => Ok(Self::Wma(WmaState::new(w))),
            "slope" => Ok(Self::Slope(SlopeState::new(window))),
            "atr" => Ok(Self::Atr(AtrState::new(w))),
            "adx" => Ok(Self::Adx(AdxState::new(window))),
            "cci" => Ok(Self::Cci(CciState::new(window))),
            "volatility" => Ok(Self::Volatility(VolatilityState::new(window))),
            "rsi" => Ok(Self::Rsi(RsiState::new(w))),
            "roc" | "momentum" => Ok(Self::Roc(RocState::new(w))),
            "donchian_high" => Ok(Self::Donchian(DonchianState::new(w, true))),
            "donchian_low" => Ok(Self::Donchian(DonchianState::new(w, false))),
            "bb_mid" => Ok(Self::Bollinger(BollingerState::new(w, num_std, 0))),
            "bb_upper" => Ok(Self::Bollinger(BollingerState::new(w, num_std, 1))),
            "bb_lower" => Ok(Self::Bollinger(BollingerState::new(w, num_std, -1))),
            "zscore" => Ok(Self::ZScore(ZScoreState::new(w))),
            "obv" => Ok(Self::Obv(ObvState::new())),
            "macd" => Ok(Self::Macd(MacdState::new(fast, slow, signal, 0))),
            "macd_signal" => Ok(Self::Macd(MacdState::new(fast, slow, signal, 1))),
            "macd_hist" => Ok(Self::Macd(MacdState::new(fast, slow, signal, 2))),
            other => Err(format!("Unsupported streaming indicator kind: {other:?}")),
        }
    }

    fn update(&mut self, high: f64, low: f64, close: f64, volume: f64) -> f64 {
        match self {
            Self::Sma(s) => s.update(close),
            Self::Ema(s) => s.update(close),
            Self::Wma(s) => s.update(close),
            Self::Slope(s) => s.update(close),
            Self::Atr(s) => s.update(high, low, close),
            Self::Adx(s) => s.update(high, low, close),
            Self::Cci(s) => s.update(high, low, close),
            Self::Volatility(s) => s.update(close),
            Self::Rsi(s) => s.update(close),
            Self::Roc(s) => s.update(close),
            Self::Donchian(s) => s.update(high, low),
            Self::Bollinger(s) => s.update(close),
            Self::ZScore(s) => s.update(close),
            Self::Obv(s) => s.update(close, volume),
            Self::Macd(s) => s.update(close),
        }
    }

    fn current(&self) -> f64 {
        match self {
            Self::Sma(s) => s.val,
            Self::Ema(s) => s.current(),
            Self::Wma(s) => s.val,
            Self::Slope(s) => s.val,
            Self::Atr(s) => s.val,
            Self::Adx(s) => s.val,
            Self::Cci(s) => s.val,
            Self::Volatility(s) => s.val,
            Self::Rsi(s) => s.val,
            Self::Roc(s) => s.val,
            Self::Donchian(s) => s.val,
            Self::Bollinger(s) => s.val,
            Self::ZScore(s) => s.val,
            Self::Obv(s) => s.val,
            Self::Macd(s) => s.val,
        }
    }
}

struct RegisteredStreamIndicator {
    field: PriceField,
    per_sym: Vec<IndicatorState>,
}

/// Multi-symbol causal streaming indicator engine shared by backtest & live execution.
pub struct StreamingIndicatorEngine {
    n_symbols: usize,
    items: HashMap<String, RegisteredStreamIndicator>,
}

impl StreamingIndicatorEngine {
    pub fn new(n_symbols: usize) -> Self {
        Self {
            n_symbols: n_symbols.max(1),
            items: HashMap::new(),
        }
    }

    pub fn register(
        &mut self,
        name: String,
        kind: &str,
        window: usize,
        fast: usize,
        slow: usize,
        signal: usize,
        num_std: f64,
    ) -> Result<(), String> {
        self.register_with_field(name, kind, window, fast, slow, signal, num_std, "close")
    }

    #[allow(clippy::too_many_arguments)]
    pub fn register_with_field(
        &mut self,
        name: String,
        kind: &str,
        window: usize,
        fast: usize,
        slow: usize,
        signal: usize,
        num_std: f64,
        field: &str,
    ) -> Result<(), String> {
        let kind_norm = kind.trim().to_ascii_lowercase();
        let parsed_price_field = match field.trim().to_ascii_lowercase().as_str() {
            "open" => PriceField::Open,
            "high" => PriceField::High,
            "low" => PriceField::Low,
            "close" | "" => PriceField::Close,
            other => {
                return Err(format!(
                    "Unknown indicator field: {other:?}; expected one of ['close', 'high', 'low', 'open']."
                ));
            }
        };
        let eff_field = match kind_norm.as_str() {
            "volume_sma" => PriceField::Volume,
            "turnover_sma" => PriceField::Turnover,
            "sma" | "ema" | "wma" | "slope" => parsed_price_field,
            _ => PriceField::Close,
        };
        let mut per_sym = Vec::with_capacity(self.n_symbols);
        for _ in 0..self.n_symbols {
            per_sym.push(IndicatorState::new(kind, window, fast, slow, signal, num_std)?);
        }
        self.items.insert(
            name,
            RegisteredStreamIndicator {
                field: eff_field,
                per_sym,
            },
        );
        Ok(())
    }

    #[allow(clippy::too_many_arguments)]
    pub fn update_ohlcv(
        &mut self,
        symbol_idx: usize,
        open: f64,
        high: f64,
        low: f64,
        close: f64,
        volume: f64,
        turnover: f64,
    ) {
        for reg in self.items.values_mut() {
            if let Some(st) = reg.per_sym.get_mut(symbol_idx) {
                let c = match reg.field {
                    PriceField::Open => open,
                    PriceField::High => high,
                    PriceField::Low => low,
                    PriceField::Close => close,
                    PriceField::Volume => volume,
                    PriceField::Turnover => {
                        if turnover.is_finite() && turnover >= 0.0 {
                            turnover
                        } else {
                            close * volume
                        }
                    }
                };
                st.update(high, low, c, volume);
            }
        }
    }

    pub fn update_bar(&mut self, symbol_idx: usize, high: f64, low: f64, close: f64, volume: f64) {
        self.update_ohlcv(symbol_idx, close, high, low, close, volume, close * volume);
    }

    pub fn update_price(&mut self, symbol_idx: usize, price: f64, volume: f64) {
        self.update_ohlcv(symbol_idx, price, price, price, price, volume, price * volume);
    }

    pub fn value(&self, name: &str, symbol_idx: usize) -> f64 {
        self.items
            .get(name)
            .and_then(|r| r.per_sym.get(symbol_idx))
            .map_or(f64::NAN, IndicatorState::current)
    }

    #[inline]
    pub fn is_empty(&self) -> bool {
        self.items.is_empty()
    }

    pub fn names(&self) -> Vec<String> {
        self.items.keys().cloned().collect()
    }
}
