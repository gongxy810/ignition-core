"""规格 4.1：到期结算价的风险中性分布。输入 IV、尾部收益率均为小数。"""
from __future__ import annotations

import math
import numpy as np
from scipy.integrate import cumulative_trapezoid
from scipy.interpolate import CubicSpline
from scipy.special import ndtr

integrate = np.trapezoid if hasattr(np, 'trapezoid') else np.trapz


def kernel(k, theta: float, rho: float, psi: float) -> tuple[np.ndarray, ...]:
    if not (np.isfinite([theta, rho, psi]).all() and theta > 0 and abs(rho) < 1 and psi >= 0):
        raise ValueError('无有效 eSSVI 参数')
    k = np.asarray(k, float)
    z = psi * k + rho * theta
    a = (1 - rho**2) * theta**2
    rad = np.sqrt(z**2 + a)
    w = (theta + rho * psi * k + rad) / 2
    wp = psi * (rho + z / rad) / 2
    wpp = psi**2 * a / (2 * rad**3)
    g = (1 - k * wp / (2 * w))**2 - wp**2 / 4 * (1 / w + 0.25) + wpp / 2
    return w, wp, wpp, np.maximum(g, 0)


def _analytic(K, F, theta, rho, psi):
    k = np.log(K / F)
    w, wp, _, g = kernel(k, theta, rho, psi)
    root = np.sqrt(w)
    d2 = -k / root - root / 2
    phi = np.exp(-0.5 * d2**2) / math.sqrt(2 * math.pi)
    return g * phi / (K * root), np.clip(ndtr(-d2) + wp * phi / (2 * root), 0, 1)


def _normalize(grid, pdf):
    mass = float(integrate(pdf, grid))
    if not math.isfinite(mass) or mass <= 1e-12:
        raise ValueError('网格内概率质量不足')
    return pdf / mass, mass


def compute_closed_form_rnd(K_grid, F_imp: float, theta: float, rho: float, psi: float):
    pdf, cdf, _ = _closed_form_rnd(K_grid, F_imp, theta, rho, psi)
    return pdf, cdf


def _closed_form_rnd(K_grid, F_imp: float, theta: float, rho: float, psi: float):
    K = np.asarray(K_grid, float)
    if K.ndim != 1 or len(K) < 2 or not (np.isfinite(K).all() and K[0] > 0 and np.all(np.diff(K) > 0) and F_imp > 0):
        raise ValueError('无效的行权价网格或远期')
    pdf, cdf = _analytic(K, F_imp, theta, rho, psi)
    if not np.isfinite(cdf).all() or np.any(np.diff(cdf) < -1e-7):
        raise ValueError('解析累积概率不单调')
    pdf, mass = _normalize(K, pdf)
    return pdf, np.maximum.accumulate(cdf), mass


def flat_spline(samples):
    pts = {}
    for p in samples:
        x, v = p.get('strike'), p.get('iv')
        if x is not None and v is not None and 0 < x < math.inf and 0 < v < math.inf:
            pts[x] = v
    if len(pts) < 3:
        raise ValueError('至少需要三个有效行权价与 IV')
    x = np.array(sorted(pts))
    cubic = CubicSpline(x, [pts[k] for k in x], bc_type='clamped')
    return lambda k: cubic(np.clip(k, x[0], x[-1]))


def malz(grid, F, tau, r, samples):
    spline = flat_spline(samples)
    discount = math.exp(-r * tau)
    def call(K):
        vol = spline(K) * math.sqrt(tau)
        if np.any(vol <= 0):
            raise ValueError('样条产生非正波动率')
        d1 = np.log(F / K) / vol + vol / 2
        return discount * (F * ndtr(d1) - K * ndtr(d1 - vol))
    center = call(grid)
    h = min(F * 0.002, float(np.median(np.diff(grid))))
    for _ in range(7):
        dx = np.minimum(h, grid * 0.45)
        pdf = (call(grid + dx) - 2 * center + call(grid - dx)) / (discount * dx**2)
        if pdf.min() >= -1e-8 / F or h >= F * 0.05:
            break
        h *= 2
    removed = float(integrate(np.maximum(-pdf, 0), grid))
    pdf, mass = _normalize(grid, np.maximum(pdf, 0))
    cdf = cumulative_trapezoid(pdf, grid, initial=0)
    return pdf, np.clip(cdf, 0, 1), {'step': h, 'negative_mass_removed': removed, 'grid_mass': mass}


def distribution(s: dict, spot: float, *, n=1000, low=0.25, high=2.50, left=-0.10, right=0.10) -> dict:
    """有限网格上归一化 PDF 并积分矩；解析尾部概率直接在阈值求 CDF，不取最近网格点。"""
    F, tau, r = s.get('F'), s.get('tau'), s.get('r')
    unavailable = {'status': 'unavailable', 'degraded_mode': True}
    if not all(isinstance(x, (int, float)) and math.isfinite(x) for x in (F, tau, r, spot)) or min(F, tau, spot) <= 0:
        return {**unavailable, 'detail': '缺少有效远期、现货、利率或期限'}
    if not (isinstance(n, int) and 64 <= n <= 10000 and 0 < low < 1 < high <= 10 and -1 < left < 0 < right <= 5):
        return {**unavailable, 'detail': '网格范围或尾部阈值无效'}
    K = np.geomspace(low * F, high * F, n)
    params = s.get('essvi') or {}
    meta = {}
    try:
        if not isinstance(params, dict) or not params.get('success', True):
            raise ValueError('eSSVI 求解未收敛')
        args = [float(params[k]) for k in ('theta', 'rho', 'psi')]
        pdf, cdf, grid_mass = _closed_form_rnd(K, F, *args)
        mode = 'essvi'
        def prob(k):
            return float(_analytic(np.asarray(k), F, *args)[1])
    except (ValueError, KeyError, TypeError, OverflowError, FloatingPointError) as exc:
        mode = 'malz'
        try:
            pdf, cdf, meta = malz(K, F, tau, r, s.get('observations') or [])
        except (ValueError, TypeError, OverflowError, FloatingPointError) as err:
            return {**unavailable, 'detail': f'无可用解析曲面，样条降级失败：{err}'}
        meta['reason'] = str(exc) if isinstance(exc, ValueError) else '缺少 eSSVI 参数'
        grid_mass = meta['grid_mass']
        def prob(k):
            return float(np.interp(k, K, cdf)) if K[0] <= k <= K[-1] else None
    mean = float(integrate(K * pdf, K))
    var = float(integrate((K - mean)**2 * pdf, K))
    if not math.isfinite(var) or var <= 0:
        return {**unavailable, 'detail': '网格无法分辨分布宽度，请增加点数或缩小范围'}
    std = math.sqrt(var)
    z = (K - mean) / std
    m = {'mean': mean, 'variance': var, 'sigma': std, 'skew': float(integrate(z**3 * pdf, K)),
         'ex_kurt': float(integrate(z**4 * pdf, K)) - 3, 'mean_minus_forward': mean - F}
    # 相同均值与价格方差的对数正态，仅作图形基准。
    lv = math.log1p(var / mean**2)
    if lv <= 0 or not np.isfinite(list(m.values())).all():
        return {**unavailable, 'detail': '网格分辨率不足，矩不可用'}
    benchmark = np.exp(-(np.log(K / mean) + lv / 2)**2 / (2 * lv)) / (K * math.sqrt(2 * math.pi * lv))
    lk, rk = spot * (1 + left), spot * (1 + right)
    pr = prob(rk)
    return {'status': 'ok', 'mode': mode, 'meta': meta, 'degraded_mode': mode == 'malz' or bool(s.get('degraded_mode')),
            'model_forward': bool(s.get('degraded_mode')), 'expiry': s.get('expiry'), 'spot': spot, 'F': F, 'tau': tau, 'r': r,
            'K_grid': K.tolist(), 'rnd_pdf': pdf.tolist(), 'rnd_cdf': cdf.tolist(), 'benchmark': benchmark.tolist(),
            'grid_mass': grid_mass,
            'moments': m, 'tails': {'left': left, 'right': right, 'left_k': lk, 'right_k': rk, 'p_left': prob(lk),
                                    'p_right': None if pr is None else 1 - pr, 'p_left_10': prob(0.90 * spot)}}
