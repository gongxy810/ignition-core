"""Expected Move 与 Gamma-Theta 轨道：docs/specs/module3-5-surface-signals.md §3（规格 4.2 图 410/402/413/403/384/376/377）。

原文代码 `compute_expected_move_and_gtbr` 的口径：
  em_1sd = S·σ_ATM·√Δτ；em_straddle = √(2/π)·em_1sd（≈0.7979）
  upper = F·exp(σ_+25Δ√Δτ)，lower = F·exp(−σ_−25Δ√Δτ)（[裁切推断] 下轨按原文代码）
  ΔS_GT = √(2|Θ_strd|Δt/Γ_strd)，GTBR = S·σ_GK,30m·√Δt / ΔS_GT
Δt = 30/102060（[工程口径]）；±2-SD = F·exp(±2σ_±25Δ√Δτ)（[工程口径]）。
"""
from __future__ import annotations

import numpy as np

from app.engine.clock import YEAR_MIN
from app.engine.greeks import greeks
from app.engine.surface import b76_price

SQRT_2_PI = float(np.sqrt(2.0 / np.pi))   # 图 101
GT_DT = 30.0 / YEAR_MIN
CONFLUENCE_BAND = 0.001                    # ±0.10%


def em_block(*, S: float, F: float, tau: float, r: float, sig_atm: float, sig_25c: float | None,
             sig_25p: float | None) -> dict:
    """单一投射期限 τ（年）的 EM 与偏度修正轨道。"""
    sq = np.sqrt(tau)
    straddle_eur = float(b76_price(F, F, tau, sig_atm, True, r) + b76_price(F, F, tau, sig_atm, False, r))  # 图 410 精确式
    em_1sd = S * sig_atm * sq                                                                          # 图 403
    out = {"tau": tau, "sigma_atm": sig_atm, "em_straddle": straddle_eur, "em_straddle_approx": SQRT_2_PI * em_1sd,
           "em_1sd": em_1sd, "forward": F}
    if sig_25c is not None and sig_25p is not None:
        out["rails"] = {
            "upper_1sd": F * np.exp(sig_25c * sq), "lower_1sd": F * np.exp(-sig_25p * sq),
            "upper_2sd": F * np.exp(2 * sig_25c * sq), "lower_2sd": F * np.exp(-2 * sig_25p * sq),
            "upper_straddle": S + straddle_eur, "lower_straddle": S - straddle_eur,
        }
    else:
        out["rails"] = None
    return out


def discrete_estimates(mc0: float | None, mp0: float | None, mc_up: float | None, mp_dn: float | None) -> dict:
    """图 402 / 413。"""
    out = {"x085": None, "straddle_strangle": None}
    if mc0 is not None and mp0 is not None:
        out["x085"] = 0.85 * (mc0 + mp0)
        if mc_up is not None and mp_dn is not None:
            out["straddle_strangle"] = 0.5 * (mc0 + mp0) + 0.5 * (mc_up + mp_dn)
    return out


def gtbr(*, S: float, K0: float, tau: float, iv_c: float, iv_p: float, r: float, q: float,
         sig_gk_30m: float | None, dt: float = GT_DT) -> dict:
    """图 404/409/376/377。Γ_strd = 2Γ(K0)（原文），Θ_strd = Θ_C + Θ_P（年化）。"""
    gc = greeks(S, K0, tau, iv_c, True, r, q)
    gp = greeks(S, K0, tau, iv_p, False, r, q)
    gamma_single = float(gc["gamma"])
    gamma_strd = 2.0 * max(gamma_single, 1e-10)
    theta_strd = float(gc["theta"] + gp["theta"])
    ds = float(np.sqrt(2.0 * abs(theta_strd) * dt / gamma_strd))
    out = {"K0": K0, "gamma_strd": gamma_strd, "theta_strd_annual": theta_strd, "dt_years": dt, "delta_s_gt": ds,
           "upper_gt": S + ds, "lower_gt": S - ds}
    if sig_gk_30m is None:
        out.update(gtbr=None, status="unavailable", regime=None)
    else:
        g = S * sig_gk_30m * np.sqrt(dt) / max(ds, 1e-6)
        out.update(gtbr=float(g), status="ok", sigma_gk_30m=sig_gk_30m,
                   regime="gamma_scalp" if g > 1.0 else ("theta_harvest" if g < 1.0 else "neutral"))
    return out


def confluence(rails: dict | None, call_wall: float | None, put_wall: float | None) -> list[dict]:
    if not rails:
        return []
    out = []
    for wname, w in (("CW", call_wall), ("PW", put_wall)):
        if w is None:
            continue
        for rname in ("upper_1sd", "lower_1sd"):
            rv = rails[rname]
            if abs(w - rv) / rv <= CONFLUENCE_BAND:
                out.append({"wall": wname, "strike": w, "rail": rname, "rail_value": rv})
    return out
