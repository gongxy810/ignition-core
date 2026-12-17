"""BSM Greeks（含连续股息率 q）：docs/specs/module1-implementation.md B 节；module1-formulas.md §2 Greeks 表。

σ = max(IV, 1e-4)；τ 由调用方按交易分钟时钟给出（clock.tau_years，已含 τ_eff 下界）。
d1 = [ln(S/K) + (r − q + σ²/2)τ] / (σ√τ)，d2 = d1 − σ√τ，disc_q = e^{−qτ}
Δ_C = disc_q·N(d1)，Δ_P = −disc_q·N(−d1)
Γ = disc_q·φ(d1)/(S σ √τ)
Vanna = −disc_q·φ(d1)·d2/σ
common = disc_q·φ(d1)·(2(r−q)τ − d2 σ√τ)/(2τ σ√τ)
Charm_C = q·disc_q·N(d1) − common，Charm_P = −q·disc_q·N(−d1) − common
Speed = −(Γ/S)·(d1/(σ√τ) + 1)
Theta（年化，规格 4.2 图 409 需要）：Θ_C = −S·disc_q·φ(d1)σ/(2√τ) − rKe^{−rτ}N(d2) + qS·disc_q·N(d1)
                                   Θ_P = −S·disc_q·φ(d1)σ/(2√τ) + rKe^{−rτ}N(−d2) − qS·disc_q·N(−d1)
全部向量化（numpy 广播），用于整链与 121 点网格。
"""
from __future__ import annotations

import numpy as np
from scipy.special import ndtr

SIGMA_FLOOR = 1e-4
_INV_SQRT_2PI = 1.0 / np.sqrt(2.0 * np.pi)


def iv_to_fraction(iv, source: str):
    """module1-formulas D16：夜航社 IV 是小数，MooMoo 是百分数。统一成小数。"""
    a = np.asarray(iv, dtype=float)
    if source == "moomoo":
        return a / 100.0
    if source == "nightwatch":
        return a
    raise ValueError(f"未知 IV 来源 {source}")


def _pdf(x):
    return _INV_SQRT_2PI * np.exp(-0.5 * x * x)


def greeks(S, K, tau, iv, is_call, r: float = 0.0, q: float = 0.0) -> dict:
    """返回 delta/gamma/vanna/charm/speed 与 d1/d2（数组）。"""
    S = np.asarray(S, dtype=float)
    K = np.asarray(K, dtype=float)
    tau = np.asarray(tau, dtype=float)
    sig = np.maximum(np.asarray(iv, dtype=float), SIGMA_FLOOR)
    call = np.asarray(is_call, dtype=bool)
    sqt = np.sqrt(tau)
    ssq = sig * sqt
    d1 = (np.log(S / K) + (r - q + 0.5 * sig * sig) * tau) / ssq
    d2 = d1 - ssq
    dq = np.exp(-q * tau)
    pd1 = _pdf(d1)
    n_d1, n_md1 = ndtr(d1), ndtr(-d1)
    delta = np.where(call, dq * n_d1, -dq * n_md1)
    gamma = dq * pd1 / (S * ssq)
    vanna = -dq * pd1 * d2 / sig
    common = dq * pd1 * (2.0 * (r - q) * tau - d2 * ssq) / (2.0 * tau * ssq)
    charm = np.where(call, q * dq * n_d1 - common, -q * dq * n_md1 - common)
    speed = -(gamma / S) * (d1 / ssq + 1.0)
    dr = np.exp(-r * tau)
    t0 = -S * dq * pd1 * sig / (2.0 * sqt)
    theta = np.where(call, t0 - r * K * dr * ndtr(d2) + q * S * dq * n_d1,
                     t0 + r * K * dr * ndtr(-d2) - q * S * dq * n_md1)
    # 规格书 07 三阶：Zomma=∂Γ/∂σ、Vomma=∂Vega/∂σ；Color 保持规格原式，实测为 ∂Γ/∂τ（Haug 口径，τ=剩余期限；时间流逝方向需取负）
    zomma = gamma * (d1 * d2 - 1.0) / sig
    color = -dq * pd1 / (2.0 * S * tau * ssq) * (2.0 * q * tau + 1.0 + d1 * (2.0 * (r - q) * tau - d2 * ssq) / ssq)
    vega = S * dq * pd1 * sqt
    vomma = vega * d1 * d2 / sig
    return {"delta": delta, "gamma": gamma, "vanna": vanna, "charm": charm, "speed": speed, "theta": theta,
            "zomma": zomma, "color": color, "vomma": vomma, "d1": d1, "d2": d2}


def bsm_price(S, K, tau, iv, is_call, r: float = 0.0, q: float = 0.0):
    """仅供测试做有限差分对照。"""
    S, K, tau = (np.asarray(x, dtype=float) for x in (S, K, tau))
    sig = np.maximum(np.asarray(iv, dtype=float), SIGMA_FLOOR)
    ssq = sig * np.sqrt(tau)
    d1 = (np.log(S / K) + (r - q + 0.5 * sig * sig) * tau) / ssq
    d2 = d1 - ssq
    c = S * np.exp(-q * tau) * ndtr(d1) - K * np.exp(-r * tau) * ndtr(d2)
    p = K * np.exp(-r * tau) * ndtr(-d2) - S * np.exp(-q * tau) * ndtr(-d1)
    return np.where(np.asarray(is_call, dtype=bool), c, p)
