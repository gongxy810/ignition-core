"""合成期权链：由已知 eSSVI 参数 + 已知 F/q 生成 Black-76 价格，用来验证 3.1 曲面引擎能还原真值。纯内存，不碰 data/。"""
from __future__ import annotations

from datetime import date, datetime

import numpy as np

from app.engine.exposures import Chain
from app.engine.surface import b76_price, essvi_w, tau_surface

S0, R, Q = 700.0, 0.04, 0.012
RHO = -0.6
SIG0 = 0.18


def true_params(tau: float) -> dict:
    theta = SIG0 ** 2 * tau
    return {"tau": tau, "theta": theta, "rho": RHO, "psi": 0.5 * np.sqrt(theta)}


def make_chain(now: datetime, expiries: list[date], *, S: float = S0, half_spread: float = 0.01,
               strikes=None, sizes: bool = False) -> tuple[Chain, dict]:
    strikes = np.arange(560.0, 841.0, 5.0) if strikes is None else np.asarray(strikes, dtype=float)
    K, C, E, IV, B, A, OI = [], [], [], [], [], [], []
    truth = {}
    for e in expiries:
        tau = tau_surface(e, now)
        p = true_params(tau)
        F = S * np.exp((R - Q) * tau)
        truth[e] = {**p, "F": F}
        k = np.log(strikes / F)
        sig = np.sqrt(essvi_w(k, p["theta"], p["rho"], p["psi"]) / tau)
        for is_call in (True, False):
            px = b76_price(F, strikes, tau, sig, is_call, R)
            for kk, s, v in zip(strikes, sig, px):
                K.append(kk)
                C.append(is_call)
                E.append(e)
                IV.append(s)
                B.append(max(v - half_spread, 0.0))
                A.append(v + half_spread)
                OI.append(1000.0 if abs(kk - S) < 30 else 200.0)
    n = len(K)
    ch = Chain(strike=np.array(K), is_call=np.array(C), expiry=E, iv=np.array(IV), oi=np.array(OI),
               volume=np.array(OI) / 4, bid=np.array(B), ask=np.array(A), delta_vendor=np.full(n, np.nan),
               bid_sz=np.full(n, 50.0) if sizes else None, ask_sz=np.full(n, 30.0) if sizes else None)
    return ch, truth


def chain_rows(chain: Chain) -> list[dict]:
    """转回 MooMoo 快照行格式（IV 百分数），供服务层注入。"""
    rows = []
    for i in range(len(chain)):
        rows.append({"option_type": "CALL" if chain.is_call[i] else "PUT", "option_strike_price": float(chain.strike[i]),
                     "strike_time": chain.expiry[i].isoformat(), "option_implied_volatility": float(chain.iv[i]) * 100,
                     "option_open_interest": float(chain.oi[i]), "volume": float(chain.volume[i]),
                     "bid_price": float(chain.bid[i]), "ask_price": float(chain.ask[i]), "option_delta": None,
                     "bid_vol": 50, "ask_vol": 30, "update_time": "2026-12-10 11:00:00"})
    return rows
