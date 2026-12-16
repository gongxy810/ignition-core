"""5.4 Vanna 压降输入：本地用期权链快照直接算 VEX$,1vol（不依赖任何外部付费字段）。

标准 Black-Scholes：Vanna = ∂Δ/∂σ = −e^{−qτ}φ(d1)·d2/σ（每 1.00 σ；× 0.01 = 每 1 个 vol 点）。
逐合约：VEX_sh = −Q̂·M·Vanna·0.01，VEX$ = VEX_sh·S，Q̂ = 做市商带符号净持仓（naive：Call +OI / Put −OI，
与 module1 的 Q̂ 口径一致，所以符号约定与 exposures() 完全相同），M = 100。返回全链合计。
"""
from __future__ import annotations

import numpy as np

from app.engine.clock import YEAR_MIN
from app.engine.exposures import M, preprocess, taus
from app.engine.greeks import SIGMA_FLOOR


def _phi(x):
    return np.exp(-0.5 * x * x) / np.sqrt(2.0 * np.pi)


def vex_1vol_usd_from_arrays(S: float, K, tau, iv, oi, is_call, *, r: float = 0.0, q: float = 0.0,
                             mins_per_year: float = YEAR_MIN) -> float | None:
    """纯公式（不经 exposures 管线）。无有效合约返回 None。"""
    S = float(S)
    K, tau, iv, oi = (np.asarray(x, dtype=float) for x in (K, tau, iv, oi))
    call = np.asarray(is_call, dtype=bool)
    ok = np.isfinite(K) & (K > 0) & np.isfinite(iv) & (iv > 0) & np.isfinite(tau) & np.isfinite(oi) & (oi >= 0)
    if not (np.isfinite(S) and S > 0) or not ok.any():
        return None
    K, tau, iv, oi, call = K[ok], np.maximum(tau[ok], 1.0 / mins_per_year), np.maximum(iv[ok], SIGMA_FLOOR), oi[ok], call[ok]
    ssq = iv * np.sqrt(tau)
    d1 = (np.log(S / K) + (r - q + 0.5 * iv * iv) * tau) / ssq
    d2 = d1 - ssq
    vanna = -np.exp(-q * tau) * _phi(d1) * d2 / iv
    dealer_q = np.where(call, 1.0, -1.0) * oi                    # Q̂
    return float((-dealer_q * M * vanna * 0.01).sum() * S)


def local_vex_1vol_usd(chain, S: float, now, *, r: float = 0.0, q: float = 0.0, mins_per_year: float = YEAR_MIN) -> dict:
    """链快照 → {status, value, contracts}。缺 OI / IV 时 unavailable，不猜。"""
    if chain is None or not S or S <= 0 or getattr(chain, "oi", None) is None:
        return {"status": "unavailable", "value": None, "detail": "缺链或 OI"}
    c, _ = preprocess(chain, S)
    if len(c) == 0 or not np.isfinite(c.oi).all():
        return {"status": "unavailable", "value": None, "detail": "清洗后无有效合约 / OI"}
    v = vex_1vol_usd_from_arrays(S, c.strike, taus(c, now, mins_per_year), c.iv, c.oi,
                                 c.is_call, r=r, q=q, mins_per_year=mins_per_year)
    return {"status": "ok" if v is not None else "unavailable", "value": v, "contracts": int(len(c))}
