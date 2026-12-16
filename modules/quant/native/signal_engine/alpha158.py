"""Native 157-column Alpha158 feature generator (VWAP0 permanently dropped, zero Qlib).

Optimized for real-scale panels (500 stocks x 10 years <= 4 s) with zero catastrophic
cancellation (window-centered OLS, pre-centered moments, fused single-pass BETA/RSQR/RESI
and fused QTLU/QTLD, plus cache-friendly column-sharded GIL-releasing threading for wide panels).
"""
from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor

import numpy as np

from .. import formula as F

try:
    import bottleneck as _bn
except ImportError:  # pragma: no cover
    _bn = None

WINDOWS: tuple[int, ...] = (5, 10, 20, 30, 60)
EPS = 1e-12
_CHUNK_COLS = 64

KBAR_NAMES: tuple[str, ...] = (
    "KMID", "KLEN", "KMID2", "KUP", "KUP2", "KLOW", "KLOW2", "KSFT", "KSFT2",
)
PRICE_NAMES: tuple[str, ...] = (
    "OPEN0", "HIGH0", "LOW0",  # VWAP0 excluded
)
ROLLING_OPS: tuple[str, ...] = (
    "ROC", "MA", "STD", "BETA", "RSQR", "RESI", "MAX", "MIN", "QTLU", "QTLD",
    "RANK", "RSV", "IMAX", "IMIN", "IMXD", "CORR", "CORD", "CNTP", "CNTN", "CNTD",
    "SUMP", "SUMN", "SUMD", "VMA", "VSTD", "WVMA", "VSUMP", "VSUMN", "VSUMD",
)


def alpha158_names() -> list[str]:
    """Return the exact fixed 157 column names of TALYX Alpha158 (VWAP0 permanently excluded)."""
    names: list[str] = [*KBAR_NAMES, *PRICE_NAMES]
    for op in ROLLING_OPS:
        for d in WINDOWS:
            names.append(f"{op}{d}")
    return names


ALPHA158_NAMES: tuple[str, ...] = tuple(alpha158_names())
assert len(ALPHA158_NAMES) == 157  # noqa: S101


def _fast_move_mean(arr: np.ndarray, d: int) -> np.ndarray:
    t_len = arr.shape[0]
    if t_len == 0 or d < 1:
        return np.full_like(arr, np.nan)
    win = min(int(d), t_len)
    if _bn is not None:
        center = F._col_center(arr)
        return _bn.move_mean(arr - center[None, :], window=win, min_count=1, axis=0) + center[None, :]
    return F.op_mean(arr, win, min_periods=1)


def _fast_move_sum(arr: np.ndarray, d: int) -> np.ndarray:
    t_len = arr.shape[0]
    if t_len == 0 or d < 1:
        return np.full_like(arr, np.nan)
    win = min(int(d), t_len)
    if _bn is not None:
        return _bn.move_sum(arr, window=win, min_count=1, axis=0)
    return F.op_sum(arr, win, min_periods=1)


def _fast_move_std(arr: np.ndarray, d: int) -> np.ndarray:
    t_len = arr.shape[0]
    if t_len < 2 or d < 2:
        return np.full_like(arr, np.nan)
    win = min(int(d), t_len)
    if _bn is not None:
        center = F._col_center(arr)
        shifted = arr - center[None, :]
        mean = _bn.move_mean(shifted, window=win, min_count=2, axis=0)
        var = _bn.move_var(shifted, window=win, min_count=2, ddof=1, axis=0)
        out = np.sqrt(np.maximum(var, 0.0))
        out[~np.isfinite(var)] = np.nan
        bad = np.isfinite(var) & ((mean * mean) > F._CANCEL_RATIO * np.maximum(var, 0.0))
        if bad.any():
            r_bad, c_bad = np.nonzero(bad)
            out[r_bad, c_bad] = F._repair_std_cells(arr, win, r_bad, c_bad, ddof=1, min_count=2)
        return out
    return F.op_std(arr, win, min_periods=2)


def _fast_quantiles_pair(arr: np.ndarray, d: int, q_lo: float = 0.2, q_hi: float = 0.8) -> tuple[np.ndarray, np.ndarray]:
    """Compute rolling (q_lo, q_hi) quantiles together via sliding_window_view + np.partition."""
    t_len, n_cols = arr.shape
    out_lo = np.full((t_len, n_cols), np.nan, dtype=np.float64)
    out_hi = np.full((t_len, n_cols), np.nan, dtype=np.float64)
    if t_len == 0 or d < 1:
        return out_lo, out_hi

    warm = min(d - 1, t_len)
    for t in range(warm):
        sub = arr[:t + 1]
        if not np.isnan(sub).any():
            out_lo[t] = np.quantile(sub, q_lo, axis=0)
            out_hi[t] = np.quantile(sub, q_hi, axis=0)
        else:
            out_lo[t] = np.nanquantile(sub, q_lo, axis=0)
            out_hi[t] = np.nanquantile(sub, q_hi, axis=0)

    if t_len < d:
        return out_lo, out_hi

    pos_lo = q_lo * (d - 1)
    i_lo0, i_lo1 = int(np.floor(pos_lo)), int(np.ceil(pos_lo))
    frac_lo = pos_lo - i_lo0
    pos_hi = q_hi * (d - 1)
    i_hi0, i_hi1 = int(np.floor(pos_hi)), int(np.ceil(pos_hi))
    frac_hi = pos_hi - i_hi0
    kth = sorted({i_lo0, i_lo1, i_hi0, i_hi1})

    for c0 in range(0, n_cols, _CHUNK_COLS):
        c1 = min(c0 + _CHUNK_COLS, n_cols)
        chunk = np.ascontiguousarray(arr[:, c0:c1])
        view = np.lib.stride_tricks.sliding_window_view(chunk, d, axis=0)
        if not np.isnan(chunk).any():
            part = np.partition(view, kth, axis=-1)
            out_lo[d - 1:, c0:c1] = (
                part[:, :, i_lo0] if i_lo0 == i_lo1
                else part[:, :, i_lo0] + frac_lo * (part[:, :, i_lo1] - part[:, :, i_lo0])
            )
            out_hi[d - 1:, c0:c1] = (
                part[:, :, i_hi0] if i_hi0 == i_hi1
                else part[:, :, i_hi0] + frac_hi * (part[:, :, i_hi1] - part[:, :, i_hi0])
            )
        else:
            import pandas as pd
            df_c = pd.DataFrame(chunk)
            out_lo[d - 1:, c0:c1] = df_c.rolling(d, min_periods=1).quantile(q_lo).to_numpy(dtype=np.float64)[d - 1:]
            out_hi[d - 1:, c0:c1] = df_c.rolling(d, min_periods=1).quantile(q_hi).to_numpy(dtype=np.float64)[d - 1:]
    return out_lo, out_hi


def _prepare_corr_cache(x: np.ndarray, y: np.ndarray):
    """Precompute shared O(T*N) centered products once for all 5 windows of CORR / CORD."""
    if _bn is None:
        return None
    ok = np.isfinite(x) & np.isfinite(y)
    cx = F._col_center(np.where(ok, x, np.nan))
    cy = F._col_center(np.where(ok, y, np.nan))
    xs = np.where(ok, x - cx[None, :], 0.0)
    ys = np.where(ok, y - cy[None, :], 0.0)
    return ok.astype(np.float64), xs, ys, xs * xs, ys * ys, xs * ys


def _corr_from_cache(cache, x: np.ndarray, y: np.ndarray, d: int) -> np.ndarray:
    t_len = x.shape[0]
    if t_len < 2 or d < 2:
        return np.full_like(x, np.nan)
    if cache is None:
        return F.op_corr(x, y, d)
    win = min(int(d), t_len)
    okf, xs, ys, x2, y2, xy = cache
    cnt = _bn.move_sum(okf, window=win, min_count=1, axis=0)
    sx = _bn.move_sum(xs, window=win, min_count=1, axis=0)
    sy = _bn.move_sum(ys, window=win, min_count=1, axis=0)
    sxx = _bn.move_sum(x2, window=win, min_count=1, axis=0)
    syy = _bn.move_sum(y2, window=win, min_count=1, axis=0)
    sxy = _bn.move_sum(xy, window=win, min_count=1, axis=0)
    denom = np.maximum(cnt, 1.0)
    with np.errstate(divide="ignore", invalid="ignore"):
        mx2 = (sx * sx) / denom
        my2 = (sy * sy) / denom
        cov = sxy - (sx * sy) / denom
        vx = sxx - mx2
        vy = syy - my2
        out = np.where((cnt >= 2) & (vx > 0.0) & (vy > 0.0), cov / np.sqrt(vx * vy), np.nan)
    out = np.clip(out, -1.0, 1.0)
    bad = (cnt >= 2) & ((mx2 > F._CANCEL_RATIO * np.maximum(vx, 0.0)) | (my2 > F._CANCEL_RATIO * np.maximum(vy, 0.0)))
    if bad.any():
        r_bad, c_bad = np.nonzero(bad)
        out[r_bad, c_bad] = F._repair_cov_corr_cells(x, y, win, r_bad, c_bad, corr=True, min_periods=2)
    return out


def _compute_slice(
    o: np.ndarray,
    h: np.ndarray,
    l_: np.ndarray,
    c: np.ndarray,
    v: np.ndarray,
    keep: set[str] | None,
) -> dict[str, np.ndarray]:
    def want(name: str) -> bool:
        return keep is None or name in keep

    out: dict[str, np.ndarray] = {}

    with np.errstate(divide="ignore", invalid="ignore"):
        hl_eps = (h - l_) + EPS
        c_eps = c + EPS
        o_eps = o + EPS
        max_oc = np.maximum(o, c)
        min_oc = np.minimum(o, c)

        # ---- Kbar (9) ----
        if want("KMID"):
            out["KMID"] = (c - o) / o_eps
        if want("KLEN"):
            out["KLEN"] = (h - l_) / o_eps
        if want("KMID2"):
            out["KMID2"] = (c - o) / hl_eps
        if want("KUP"):
            out["KUP"] = (h - max_oc) / o_eps
        if want("KUP2"):
            out["KUP2"] = (h - max_oc) / hl_eps
        if want("KLOW"):
            out["KLOW"] = (min_oc - l_) / o_eps
        if want("KLOW2"):
            out["KLOW2"] = (min_oc - l_) / hl_eps
        if want("KSFT"):
            out["KSFT"] = (2.0 * c - h - l_) / o_eps
        if want("KSFT2"):
            out["KSFT2"] = (2.0 * c - h - l_) / hl_eps

        # ---- Price (3; VWAP0 permanently dropped) ----
        if want("OPEN0"):
            out["OPEN0"] = o / c_eps
        if want("HIGH0"):
            out["HIGH0"] = h / c_eps
        if want("LOW0"):
            out["LOW0"] = l_ / c_eps

        # ---- Shared intermediates ----
        ref_c1 = F.op_ref(c, 1)
        ref_v1 = F.op_ref(v, 1)
        dc = c - ref_c1
        dv = v - ref_v1
        log_v1 = np.log(np.where(v >= 0.0, v + 1.0, np.nan))
        ret_c = c / (ref_c1 + EPS)
        log_vol_ratio = np.log(np.where((v >= 0.0) & (ref_v1 >= 0.0), v / (ref_v1 + EPS) + 1.0, np.nan))
        up_flag = np.where(np.isnan(c) | np.isnan(ref_c1), np.nan, (c > ref_c1).astype(np.float64))
        dn_flag = np.where(np.isnan(c) | np.isnan(ref_c1), np.nan, (c < ref_c1).astype(np.float64))
        pos_dc = np.where(np.isnan(dc), np.nan, np.maximum(dc, 0.0))
        neg_dc = np.where(np.isnan(dc), np.nan, np.maximum(-dc, 0.0))
        abs_dc = np.abs(dc)
        wv_series = np.abs(c / (ref_c1 + EPS) - 1.0) * v
        pos_dv = np.where(np.isnan(dv), np.nan, np.maximum(dv, 0.0))
        neg_dv = np.where(np.isnan(dv), np.nan, np.maximum(-dv, 0.0))
        abs_dv = np.abs(dv)

        need_any_corr = any(want(f"CORR{d}") for d in WINDOWS)
        need_any_cord = any(want(f"CORD{d}") for d in WINDOWS)
        corr_cache = _prepare_corr_cache(c, log_v1) if need_any_corr else None
        cord_cache = _prepare_corr_cache(ret_c, log_vol_ratio) if need_any_cord else None

        v_eps = v + EPS

        for d in WINDOWS:
            if want(f"ROC{d}"):
                out[f"ROC{d}"] = F.op_ref(c, d) / c_eps
            if want(f"MA{d}"):
                out[f"MA{d}"] = _fast_move_mean(c, d) / c_eps
            if want(f"STD{d}"):
                out[f"STD{d}"] = _fast_move_std(c, d) / c_eps

            need_beta = want(f"BETA{d}")
            need_rsqr = want(f"RSQR{d}")
            need_resi = want(f"RESI{d}")
            if need_beta or need_rsqr or need_resi:
                slope, rsqr, resi = F.rolling_ols_all(c, d)
                if need_beta:
                    out[f"BETA{d}"] = slope / c_eps
                if need_rsqr:
                    out[f"RSQR{d}"] = rsqr
                if need_resi:
                    out[f"RESI{d}"] = resi / c_eps

            need_max = want(f"MAX{d}") or want(f"RSV{d}")
            need_min = want(f"MIN{d}") or want(f"RSV{d}")
            hi_d = F.op_max(h, d) if need_max else None
            lo_d = F.op_min(l_, d) if need_min else None
            if want(f"MAX{d}"):
                out[f"MAX{d}"] = hi_d / c_eps
            if want(f"MIN{d}"):
                out[f"MIN{d}"] = lo_d / c_eps

            need_qtlu = want(f"QTLU{d}")
            need_qtld = want(f"QTLD{d}")
            if need_qtlu or need_qtld:
                q_lo, q_hi = _fast_quantiles_pair(c, d, 0.2, 0.8)
                if need_qtlu:
                    out[f"QTLU{d}"] = q_hi / c_eps
                if need_qtld:
                    out[f"QTLD{d}"] = q_lo / c_eps

            if want(f"RANK{d}"):
                out[f"RANK{d}"] = F.op_rank(c, d)
            if want(f"RSV{d}"):
                out[f"RSV{d}"] = (c - lo_d) / (hi_d - lo_d + EPS)

            need_imax = want(f"IMAX{d}") or want(f"IMXD{d}")
            need_imin = want(f"IMIN{d}") or want(f"IMXD{d}")
            imax_d = F.op_idxmax(h, d) if need_imax else None
            imin_d = F.op_idxmin(l_, d) if need_imin else None
            if want(f"IMAX{d}"):
                out[f"IMAX{d}"] = imax_d / float(d)
            if want(f"IMIN{d}"):
                out[f"IMIN{d}"] = imin_d / float(d)
            if want(f"IMXD{d}"):
                out[f"IMXD{d}"] = (imax_d - imin_d) / float(d)

            if want(f"CORR{d}"):
                out[f"CORR{d}"] = _corr_from_cache(corr_cache, c, log_v1, d)
            if want(f"CORD{d}"):
                out[f"CORD{d}"] = _corr_from_cache(cord_cache, ret_c, log_vol_ratio, d)

            need_cntp = want(f"CNTP{d}") or want(f"CNTD{d}")
            need_cntn = want(f"CNTN{d}") or want(f"CNTD{d}")
            cntp = _fast_move_mean(up_flag, d) if need_cntp else None
            cntn = _fast_move_mean(dn_flag, d) if need_cntn else None
            if want(f"CNTP{d}"):
                out[f"CNTP{d}"] = cntp
            if want(f"CNTN{d}"):
                out[f"CNTN{d}"] = cntn
            if want(f"CNTD{d}"):
                out[f"CNTD{d}"] = cntp - cntn

            need_sump = want(f"SUMP{d}") or want(f"SUMD{d}")
            need_sumn = want(f"SUMN{d}") or want(f"SUMD{d}")
            if need_sump or need_sumn:
                den = _fast_move_sum(abs_dc, d) + EPS
                sp = _fast_move_sum(pos_dc, d) / den if need_sump else None
                sn = _fast_move_sum(neg_dc, d) / den if need_sumn else None
                if want(f"SUMP{d}"):
                    out[f"SUMP{d}"] = sp
                if want(f"SUMN{d}"):
                    out[f"SUMN{d}"] = sn
                if want(f"SUMD{d}"):
                    out[f"SUMD{d}"] = sp - sn

            if want(f"VMA{d}"):
                out[f"VMA{d}"] = _fast_move_mean(v, d) / v_eps
            if want(f"VSTD{d}"):
                out[f"VSTD{d}"] = _fast_move_std(v, d) / v_eps
            if want(f"WVMA{d}"):
                out[f"WVMA{d}"] = _fast_move_std(wv_series, d) / (_fast_move_mean(wv_series, d) + EPS)

            need_vsump = want(f"VSUMP{d}") or want(f"VSUMD{d}")
            need_vsumn = want(f"VSUMN{d}") or want(f"VSUMD{d}")
            if need_vsump or need_vsumn:
                vden = _fast_move_sum(abs_dv, d) + EPS
                vsp = _fast_move_sum(pos_dv, d) / vden if need_vsump else None
                vsn = _fast_move_sum(neg_dv, d) / vden if need_vsumn else None
                if want(f"VSUMP{d}"):
                    out[f"VSUMP{d}"] = vsp
                if want(f"VSUMN{d}"):
                    out[f"VSUMN{d}"] = vsn
                if want(f"VSUMD{d}"):
                    out[f"VSUMD{d}"] = vsp - vsn

    for arr in out.values():
        arr[~np.isfinite(arr)] = np.nan
    return out


def compute_alpha158(
    open_: np.ndarray,
    high: np.ndarray,
    low: np.ndarray,
    close: np.ndarray,
    volume: np.ndarray,
    *,
    only: set[str] | list[str] | None = None,
) -> dict[str, np.ndarray]:
    """Compute the exact 157-column Alpha158 feature dictionary in canonical column order.

    ``VWAP0`` is permanently omitted so Alpha158 never suffers turnover-source feature drift.
    """
    o = np.asarray(open_, dtype=np.float64)
    h = np.asarray(high, dtype=np.float64)
    l_ = np.asarray(low, dtype=np.float64)
    c = np.asarray(close, dtype=np.float64)
    v = np.asarray(volume, dtype=np.float64)
    keep = set(only) if only is not None else None
    ordered_names = [name for name in ALPHA158_NAMES if keep is None or name in keep]
    n_days, n_cols = c.shape

    n_workers = min(12, os.cpu_count() or 1)
    if n_cols < 32 or n_workers <= 1:
        raw = _compute_slice(o, h, l_, c, v, keep)
        return {name: raw[name] for name in ordered_names}

    # Column-sharded parallel execution writing directly into preallocated outputs (all ops release GIL).
    bounds = np.linspace(0, n_cols, n_workers + 1, dtype=int)
    slices = [(int(bounds[i]), int(bounds[i + 1])) for i in range(n_workers) if bounds[i + 1] > bounds[i]]
    out = {name: np.empty((n_days, n_cols), dtype=np.float64) for name in ordered_names}

    def _run_shard(span: tuple[int, int]) -> None:
        c0, c1 = span
        shard = _compute_slice(
            np.ascontiguousarray(o[:, c0:c1]),
            np.ascontiguousarray(h[:, c0:c1]),
            np.ascontiguousarray(l_[:, c0:c1]),
            np.ascontiguousarray(c[:, c0:c1]),
            np.ascontiguousarray(v[:, c0:c1]),
            keep,
        )
        for name in ordered_names:
            out[name][:, c0:c1] = shard[name]

    with ThreadPoolExecutor(max_workers=len(slices)) as pool:
        list(pool.map(_run_shard, slices))
    return out
