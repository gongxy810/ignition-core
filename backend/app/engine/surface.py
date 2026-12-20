"""实时曲面：docs/specs/module3-5-surface-signals.md §1（规格 3.1）与 §2（规格 3.2 曲面衍生指标）。

全部为纯函数（numpy/scipy），由服务层在后台线程调用。
- 时钟：0DTE 用 D12 交易分钟时钟；跨日用 τ_eff（f_on=0.40，§1.2，[裁切推断] 分母 405）。
- 隐含远期 / q_HTB：图 41/48（[裁切推断] 权重分母）；S_esc = S（无分红日程，降级）。
- IV：Black-76 远期口径从 OTM 中间价反解（未做去美式化，降级 §1.4）。
- eSSVI：逐行移植原文 calibrate_arbitrage_free_essvi（SLSQP）；Raw SVI 仅单期限诊断。
- 固定 Δ：远期 Δ 不动点（§2，[工程口径]）。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

import numpy as np
from scipy.optimize import brentq, minimize
from scipy.special import ndtr, ndtri

from app.engine.clock import MIN_PER_DAY, is_trading_day, remaining_minutes, tau_years
from app.engine.exposures import Chain
from app.timeutil import ET

F_ON = 0.40                 # 图 119
PAIR_LN_MAX = 0.08          # 图 36
PAIR_DECAY = 10.0           # 图 48
PAIR_EPS = 0.01             # 图 48
MIN_PAIRS = 3               # 第 1372 行后：有效配对 < 3
REL_SPREAD_MAX = 0.80       # 图 95
IV_LO, IV_HI = 1e-4, 5.0
MIN_SLICE_POINTS = 5        # [工程口径] 少于 5 个有效 OTM 点不校准
DELTA_GRID = [-0.10, -0.20, -0.30, -0.40, 0.0, 0.40, 0.30, 0.20, 0.10]  # 0.0 = ATM
LIQ_EPS = 1e-6              # [工程口径] 图 314 的 ε
DEGRADATIONS = [
    "未做去美式化（Bjerksund-Stensland 未实现）；以 OTM 合约 Black-76 反解 IV 代替（§1.4）",
    "无离散分红日程：S_esc = S，分红并入 q_HTB（§1.3）",
    "曲面随链快照刷新（MooMoo 300 s），非原文 2–5 秒（§1.5）",
    "Tilt/Richness 的 txn 版本无定义 → unavailable（§2）",
]


# ---------------- 时钟（§1.2）----------------
def overnights(expiry: date, now: datetime) -> int:
    """N_on：(today, expiry] 内的交易日个数（每个前面有一个隔夜；周末计 1 次）。"""
    d = now.astimezone(ET).date() + timedelta(days=1)
    n = 0
    while d <= expiry:
        if is_trading_day(d):
            n += 1
        d += timedelta(days=1)
    return n


def tau_surface(expiry: date, now: datetime) -> float:
    """0DTE：max(M_rem,1)/102060（图 124）；DTE≥1：(1/252)[(1−f_on)·M_tot/405 + f_on·N_on]（图 51）。"""
    today = now.astimezone(ET).date()
    if expiry <= today:
        return tau_years(expiry, now)
    m_tot = remaining_minutes(expiry, now)
    return ((1.0 - F_ON) * m_tot / MIN_PER_DAY + F_ON * overnights(expiry, now)) / 252.0


# ---------------- Black-76 ----------------
def b76_price(F, K, tau, sig, is_call, r):
    F, K, tau, sig = (np.asarray(x, dtype=float) for x in (F, K, tau, sig))
    s = np.maximum(sig, IV_LO) * np.sqrt(tau)
    d1 = (np.log(F / K) + 0.5 * s * s) / s
    d2 = d1 - s
    df = np.exp(-r * tau)
    c = df * (F * ndtr(d1) - K * ndtr(d2))
    p = df * (K * ndtr(-d2) - F * ndtr(-d1))
    return np.where(np.asarray(is_call, dtype=bool), c, p)


def b76_vega(F, K, tau, sig, r):
    s = np.maximum(np.asarray(sig, dtype=float), IV_LO) * np.sqrt(tau)
    d1 = (np.log(F / K) + 0.5 * s * s) / s
    return np.exp(-r * tau) * F * np.sqrt(tau) * np.exp(-0.5 * d1 * d1) / np.sqrt(2 * np.pi)


def implied_vol_b76(price: float, F: float, K: float, tau: float, is_call: bool, r: float) -> float:
    """Brent 反解；价格越出 [内在价值, 上界] 返回 nan。"""
    df = np.exp(-r * tau)
    intrinsic = df * max(F - K, 0.0) if is_call else df * max(K - F, 0.0)
    upper = df * F if is_call else df * K
    if not (price > intrinsic + 1e-12 and price < upper):
        return float("nan")
    f = lambda s: float(b76_price(F, K, tau, s, is_call, r)) - price  # noqa: E731
    try:
        if f(IV_LO) * f(IV_HI) > 0:
            return float("nan")
        return float(brentq(f, IV_LO, IV_HI, xtol=1e-10, maxiter=200))
    except (ValueError, RuntimeError):
        return float("nan")


# ---------------- 隐含远期（§1.3，图 41/48）----------------
def implied_forward(K, mC, mP, sprC, sprP, S: float, tau: float, r: float) -> dict:
    K, mC, mP, sprC, sprP = (np.asarray(x, dtype=float) for x in (K, mC, mP, sprC, sprP))
    lnm = np.abs(np.log(K / S))
    sel = lnm <= PAIR_LN_MAX
    n = int(sel.sum())
    if n < MIN_PAIRS:
        return {"status": "insufficient_sample", "pairs": n, "F": None, "q_htb": None, "r2": None}
    k, c, p, w = K[sel], mC[sel], mP[sel], np.exp(-PAIR_DECAY * lnm[sel]) / (sprC[sel] + sprP[sel] + PAIR_EPS) ** 2
    F = float(np.sum(w * (k + np.exp(r * tau) * (c - p))) / np.sum(w))
    q_htb = r - np.log(F / S) / tau  # S_esc = S（降级）
    y = c - p
    A = np.vstack([np.ones_like(k), k]).T
    coef, *_ = np.linalg.lstsq(A, y, rcond=None)
    ss_res = float(np.sum((y - A @ coef) ** 2))
    ss_tot = float(np.sum((y - y.mean()) ** 2))
    r2 = 1.0 - ss_res / ss_tot if ss_tot > 0 else None
    return {"status": "ok", "pairs": n, "F": F, "q_htb": float(q_htb), "r2": r2}


# ---------------- 单到期日切片（§1.1）----------------
def build_slice(chain: Chain, expiry: date, S: float, now: datetime, r: float) -> dict:
    m = np.array([e == expiry for e in chain.expiry], dtype=bool)
    tau = tau_surface(expiry, now)
    base = {"expiry": expiry.isoformat(), "tau": tau}
    if not m.any() or tau <= 0:
        return {**base, "status": "unavailable"}
    K, call, bid, ask = chain.strike[m], chain.is_call[m], chain.bid[m], chain.ask[m]
    mid = (bid + ask) / 2.0
    with np.errstate(divide="ignore", invalid="ignore"):
        rel = np.where(mid > 0, (ask - bid) / mid, np.inf)
    ok = (bid > 0) & (ask >= bid) & (rel <= REL_SPREAD_MAX)
    dropped = {"bid0_or_wide": int((~ok).sum())}
    # 同价对
    cK = {float(k): i for i, (k, c, o) in enumerate(zip(K, call, ok)) if c and o}
    pK = {float(k): i for i, (k, c, o) in enumerate(zip(K, call, ok)) if (not c) and o}
    both = sorted(set(cK) & set(pK))
    fw = implied_forward([k for k in both], [mid[cK[k]] for k in both], [mid[pK[k]] for k in both],
                         [ask[cK[k]] - bid[cK[k]] for k in both], [ask[pK[k]] - bid[pK[k]] for k in both], S, tau, r)
    if fw["status"] != "ok":
        return {**base, "status": "insufficient_sample", "forward": fw, "dropped": dropped}
    F = fw["F"]
    df = np.exp(-r * tau)
    intrinsic = np.where(call, df * np.maximum(F - K, 0), df * np.maximum(K - F, 0))
    below = ok & (mid < intrinsic)
    ok &= ~below
    dropped["below_intrinsic"] = int(below.sum())
    iv = np.full(len(K), np.nan)
    for i in np.flatnonzero(ok):
        iv[i] = implied_vol_b76(float(mid[i]), F, float(K[i]), tau, bool(call[i]), r)
    # OTM 选择：K<F 用 Put，K>F 用 Call；离 F 最近的行权价取两者均值
    strikes = np.unique(K[ok & ~np.isnan(iv)])
    if not len(strikes):
        return {**base, "status": "insufficient_sample", "forward": fw, "dropped": dropped}
    k_atm = float(strikes[np.argmin(np.abs(strikes - F))])
    pts = []
    for k in strikes:
        ic = np.flatnonzero((K == k) & call & ok & ~np.isnan(iv))
        ip = np.flatnonzero((K == k) & ~call & ok & ~np.isnan(iv))
        if k == k_atm and len(ic) and len(ip):
            s = 0.5 * (iv[ic[0]] + iv[ip[0]])
            src, liq_i = "avg", [ic[0], ip[0]]
        elif k < F and len(ip):
            s, src, liq_i = iv[ip[0]], "put", [ip[0]]
        elif k > F and len(ic):
            s, src, liq_i = iv[ic[0]], "call", [ic[0]]
        else:
            continue
        pts.append((float(k), float(s), src))
    if len(pts) < MIN_SLICE_POINTS:
        return {**base, "status": "insufficient_sample", "forward": fw, "dropped": dropped, "points": len(pts)}
    kk = np.array([p[0] for p in pts])
    sig = np.array([p[1] for p in pts])
    logk = np.log(kk / F)
    out = {**base, "status": "ok", "forward": fw, "dropped": dropped,
           "strike": kk, "iv": sig, "src": [p[2] for p in pts], "k": logk, "w_mkt": sig * sig * tau,
           "vega": b76_vega(F, kk, tau, sig, r), "F": F,
           "liquidity": liquidity_score(K, call, bid, ask, chain.bid_sz[m] if chain.bid_sz is not None else None,
                                        chain.ask_sz[m] if chain.ask_sz is not None else None, F)}
    return out


# ---------------- LiquidityScore（图 314）----------------
def liquidity_score(K, call, bid, ask, bsz, asz, F: float) -> dict:
    if bsz is None or asz is None:
        return {"status": "unavailable", "detail": "无挂单量（bid_vol/ask_vol）"}
    mid = (bid + ask) / 2.0
    valid = (bid > 0) & (ask > 0) & (mid > 0)
    with np.errstate(divide="ignore", invalid="ignore"):
        score = ((ask - bid) / mid * 100.0) / (np.sqrt((bsz + asz) / 2.0) + LIQ_EPS)
    otm = np.where(call, K > F, K < F)
    out = {"status": "ok"}
    for name, msk in (("otm_call", call & otm), ("otm_put", ~call & otm), ("itm_call", call & ~otm), ("itm_put", ~call & ~otm)):
        sel = msk & valid & np.isfinite(score)
        out[name] = float(np.mean(score[sel])) if sel.any() else None
    return out


# ---------------- SVI / eSSVI（§1.5）----------------
def essvi_w(k, theta, rho, psi):
    """图 332。"""
    k = np.asarray(k, dtype=float)
    return 0.5 * (theta + rho * psi * k + np.sqrt((psi * k + rho * theta) ** 2 + (1.0 - rho ** 2) * theta ** 2))


def svi_raw_w(k, a, b, rho, m, sigma):
    """图 351。"""
    k = np.asarray(k, dtype=float)
    return a + b * (rho * (k - m) + np.sqrt((k - m) ** 2 + sigma ** 2))


def fit_raw_svi(k, w, v) -> dict:
    """单切片 Raw SVI（图 351/352）：Vega 加权最小二乘 + 图 352 约束。仅诊断。"""
    k, w, v = (np.asarray(x, dtype=float) for x in (k, w, v))
    loss = lambda p: float(np.sum(v * (w - svi_raw_w(k, *p)) ** 2))  # noqa: E731
    cons = [{"type": "ineq", "fun": lambda p: p[0] + p[1] * p[4] * np.sqrt(1 - p[2] ** 2)}]
    x0 = np.array([max(float(w.min()) * 0.5, 1e-8), 0.1, -0.3, 0.0, 0.1])
    bounds = [(-1.0, 5.0), (0.0, 10.0), (-0.999, 0.999), (-2.0, 2.0), (1e-4, 5.0)]
    res = minimize(loss, x0, method="SLSQP", bounds=bounds, constraints=cons, options={"ftol": 1e-12, "maxiter": 300})
    a, b, rho, m, sg = (float(x) for x in res.x)
    return {"a": a, "b": b, "rho": rho, "m": m, "sigma": sg, "success": bool(res.success), "loss": float(res.fun)}


def calibrate_arbitrage_free_essvi(slices: list[dict]) -> list[dict]:
    """原文 3.1 Step 3 `calibrate_arbitrage_free_essvi` 逐行移植。slices: [{'tau','k','w_mkt','vega'}]（τ 升序）。"""
    surface = []
    prev_theta, prev_psi, prev_rho_psi = 1e-6, 1e-5, 0.0
    for sl in slices:
        k_arr, w_mkt, vega_w = sl["k"], sl["w_mkt"], sl["vega"]
        idx_star = int(np.argmin(np.abs(k_arr)))
        k_star = float(k_arr[idx_star])
        theta_star = max(float(w_mkt[idx_star]), prev_theta + 1e-6)

        def eval_w(k, theta, rho, psi):
            return 0.5 * (theta + rho * psi * k + np.sqrt((psi * k + rho * theta) ** 2 + (1.0 - rho ** 2) * theta ** 2))

        # [工程口径] 数值条件化：目标除以常数 Σv·mean(w)²（argmin 不变）。原式在短期限 w~1e-4 时
        # 目标值 ~1e-12 < ftol=1e-9，SLSQP 首步即停在初值（ρ=−0.45），见 module3-5 §1.5。
        scale = 1.0 / (float(np.sum(vega_w)) * float(np.mean(w_mkt)) ** 2 + 1e-300)

        def loss(p, k_arr=k_arr, w_mkt=w_mkt, vega_w=vega_w, scale=scale):
            return scale * np.sum(vega_w * (w_mkt - eval_w(k_arr, p[0], p[1], p[2])) ** 2)

        def butterfly_bound_2(p, k_star=k_star):
            th, rh, ps = p
            denom = 1.0 + abs(rh)
            term1 = (-2.0 * rh * k_star) / denom
            th_anchor = th + rh * ps * k_star
            rad = np.sqrt(max(0.0, (2.0 * rh * k_star / denom) ** 2 + 4.0 * max(th_anchor, 1e-8) / denom))
            return (term1 + rad) - ps - 1e-6

        pt, pp, prp = prev_theta, prev_psi, prev_rho_psi
        cons = [
            {"type": "ineq", "fun": lambda p, pt=pt: p[0] - pt},
            {"type": "ineq", "fun": lambda p, pp=pp: p[2] - pp},
            {"type": "ineq", "fun": lambda p, pp=pp, prp=prp: (p[2] - pp) - abs(p[1] * p[2] - prp)},
            {"type": "ineq", "fun": lambda p: 4.0 / (1.0 + abs(p[1])) - p[2] - 1e-5},
            {"type": "ineq", "fun": butterfly_bound_2},
        ]
        init_psi = min(max(prev_psi + 0.01, 0.05), 0.8 * np.sqrt(2.0 * theta_star))
        x0 = np.array([theta_star, -0.45, max(init_psi, prev_psi + 1e-5)])
        bounds = [(prev_theta, 5.0), (-0.995, 0.995), (prev_psi, 3.99)]
        res = minimize(loss, x0, method="SLSQP", bounds=bounds, constraints=cons, options={"ftol": 1e-9, "maxiter": 200})
        th_opt, rh_opt, ps_opt = (float(x) for x in res.x)
        surface.append({"tau": sl["tau"], "theta": th_opt, "rho": rh_opt, "psi": ps_opt,
                        "success": bool(res.success), "loss": float(res.fun)})
        prev_theta, prev_psi, prev_rho_psi = th_opt, ps_opt, rh_opt * ps_opt
    return surface


def interp_params(surface: list[dict], tau: float) -> dict | None:
    """图 358 恒定期限插值；不外推（τ 超出已校准区间返回 None）。"""
    if not surface:
        return None
    taus = [p["tau"] for p in surface]
    if tau < taus[0] - 1e-12 or tau > taus[-1] + 1e-12:
        return None
    for i, p in enumerate(surface):
        if abs(p["tau"] - tau) < 1e-12:
            return dict(p)
        if i + 1 < len(surface) and p["tau"] < tau < surface[i + 1]["tau"]:
            q = surface[i + 1]
            lam = (tau - p["tau"]) / (q["tau"] - p["tau"])
            th = (1 - lam) * p["theta"] + lam * q["theta"]
            ps = (1 - lam) * p["psi"] + lam * q["psi"]
            rh = ((1 - lam) * p["rho"] * p["psi"] + lam * q["rho"] * q["psi"]) / ps
            return {"tau": tau, "theta": th, "rho": rh, "psi": ps}
    return None


def interp_total_variance(surface: list[dict], tau: float) -> dict | None:
    """Interpolate total variance at fixed log-forward moneyness, without extrapolation."""
    if not np.isfinite(tau) or tau <= 0:
        return None
    valid = []
    for p in surface:
        t, theta, rho, psi = (p[key] for key in ("tau", "theta", "rho", "psi"))
        if (p.get("success", True) and np.isfinite([t, theta, rho, psi]).all()
                and t > 0 and theta > 0 and abs(rho) < 1 and psi >= 0):
            valid.append(p)
    valid.sort(key=lambda p: p["tau"])
    for p in valid:
        if abs(p["tau"] - tau) < 1e-12:
            return {**p, "tau": tau}
    for a, b in zip(valid, valid[1:]):
        if a["tau"] < tau < b["tau"]:
            weight = (tau - a["tau"]) / (b["tau"] - a["tau"])
            near = a["theta"], a["rho"], a["psi"]
            far = b["theta"], b["rho"], b["psi"]

            def variance_at(k):
                w1, w2 = essvi_w(k, *near), essvi_w(k, *far)
                return w1 + weight * (w2 - w1)

            return {"tau": tau, "variance_at": variance_at}
    return None


def total_variance(p: dict, k):
    if "variance_at" in p:
        return p["variance_at"](k)
    return essvi_w(k, p["theta"], p["rho"], p["psi"])


def sigma_at(p: dict, k: float) -> float:
    return float(np.sqrt(max(float(total_variance(p, k)), 0.0) / p["tau"]))


def sigma_atm(p: dict) -> float:
    """[工程口径] σ_ATM = √(w(k=0)/τ)。"""
    return sigma_at(p, 0.0)


# ---------------- 固定 Δ 不动点（§2，图 267）----------------
def fwd_delta(k: float, w: float, call: bool) -> float:
    d1 = (-k + 0.5 * w) / np.sqrt(w)
    return float(ndtr(d1)) if call else float(ndtr(d1) - 1.0)


def k_for_delta(p: dict, delta: float) -> float | None:
    """Δ_BS(k, σ(k)) = δ*：Call δ>0，Put δ<0。不动点 k ← w/2 − √w·N⁻¹(δ_c)，δ_c = δ（Call）或 δ+1（Put）。"""
    call = delta > 0
    dc = delta if call else delta + 1.0
    z = float(ndtri(dc))
    w = lambda k: float(total_variance(p, k))  # noqa: E731
    k = 0.0
    for _ in range(100):
        wk = max(w(k), 1e-12)
        k_new = 0.5 * wk - np.sqrt(wk) * z
        if abs(k_new - k) < 1e-12:
            return float(k_new)
        k = k_new
    f = lambda x: fwd_delta(x, max(w(x), 1e-12), call) - delta  # noqa: E731
    try:
        return float(brentq(f, -5.0, 5.0, xtol=1e-12))
    except ValueError:
        return None


def sigma_delta(p: dict, delta: float) -> float | None:
    if delta == 0.0:
        return sigma_atm(p)
    k = k_for_delta(p, delta)
    return None if k is None else sigma_at(p, k)


def skew_metrics(p: dict) -> dict:
    """九点网格 + RR25/BF25（图 331）+ 归一化（图 317）+ Tilt quote（图 330）+ Flex（图 304）。"""
    atm = sigma_atm(p)
    sd = {d: sigma_delta(p, d) for d in (0.10, 0.15, 0.20, 0.25, 0.30, 0.40, -0.10, -0.15, -0.20, -0.25, -0.30, -0.40)}
    grid = [{"delta": d, "label": "ATM" if d == 0 else f"{d:+.2f}Δ", "iv": atm if d == 0 else sd[d]} for d in DELTA_GRID]
    c25, p25, c15, p15 = sd[0.25], sd[-0.25], sd[0.15], sd[-0.15]
    ok = None not in (c25, p25, c15, p15) and atm > 0
    return {
        "atm_iv": atm, "grid": grid,
        "normalized": [{"delta": g["delta"], "ratio": (g["iv"] / atm) if g["iv"] and atm else None} for g in grid],
        "iv_25c": c25, "iv_25p": p25,
        "rr25": (c25 - p25) if ok else None,
        "bf25": ((c25 + p25) / 2.0 - atm) if ok else None,
        "tilt_call_quote": ((c15 - atm) / atm) if ok else None,
        "tilt_put_quote": (-1.0 * (p15 - atm) / atm) if ok else None,
        "tilt_txn": {"status": "unavailable"}, "richness": {"status": "unavailable"},
        "flex": (0.5 * ((c15 + p15) / (2 * atm) + (c25 + p25) / (2 * atm) - 2.0) * 100.0) if ok else None,
    }


def normalized_skew(m: dict) -> dict:
    atm = m["atm_iv"]
    rr, bf = m["rr25"], m["bf25"]
    return {"nrr": -rr / atm if atm is not None and atm > 0 and rr is not None else None,
            "nbf": bf / atm if atm is not None and atm > 0 and bf is not None else None}


def shear(strikes: np.ndarray, iv_raw: np.ndarray, atm: float) -> float | None:
    """图 311：最近到期日 OTM 原始 σ，取有左右邻居的点。"""
    if atm is None or atm <= 0 or len(iv_raw) < 3:
        return None
    o = np.argsort(strikes)
    s = iv_raw[o]
    dev = np.abs(s[1:-1] - 0.5 * (s[:-2] + s[2:]))
    return float(np.max(dev) / atm * 100.0)


def forward_iv(s1: float, t1: float, s2: float, t2: float) -> float | None:
    """图 229。根号内为负 → None（calendar_violation）。"""
    if not np.isfinite([s1, t1, s2, t2]).all() or min(s1, s2, t1) < 0 or t2 <= t1:
        return None
    v = (s2 * s2 * t2 - s1 * s1 * t1) / (t2 - t1)
    return float(np.sqrt(v)) if np.isfinite(v) and v >= 0 else None


def event_vol(sig_term: float, sig_base: float, dte: int, n_event: int = 1) -> dict:
    """图 217。"""
    if dte <= 0 or n_event <= 0:
        return {"status": "unavailable"}
    v = max(0.0, (sig_term ** 2 * dte - sig_base ** 2 * (dte - n_event)) / n_event)
    se = float(np.sqrt(v))
    return {"status": "ok", "sigma_event": se, "event_straddle_move_pct": float(np.sqrt(2 / np.pi) * se / np.sqrt(252))}


# ---------------- 主入口 ----------------
def compute_surface(chain: Chain, S: float, now: datetime, *, r: float, events: list[date] | None = None) -> dict:
    today = now.astimezone(ET).date()
    exps = sorted({e for e in chain.expiry if e >= today})
    slices = [build_slice(chain, e, S, now, r) for e in exps]
    good = sorted((s for s in slices if s["status"] == "ok"), key=lambda s: s["tau"])
    if not good:
        return {"status": "insufficient_sample", "spot": S, "slices": [_slim(s) for s in slices],
                "degradations": DEGRADATIONS}
    params = calibrate_arbitrage_free_essvi(good)
    out_slices = []
    for sl, p in zip(good, params):
        p = {**p, "tau": sl["tau"]}
        sm = skew_metrics(p)
        sm.update(normalized_skew(sm))
        fit = essvi_w(sl["k"], p["theta"], p["rho"], p["psi"])
        out_slices.append({**_slim(sl), "essvi": p, "skew": sm,
                           "svi_raw": fit_raw_svi(sl["k"], sl["w_mkt"], sl["vega"]),
                           "rmse_iv": float(np.sqrt(np.mean((np.sqrt(np.maximum(fit, 0) / sl["tau"]) - sl["iv"]) ** 2))),
                           "points": [{"strike": float(k), "k": float(x), "iv": float(v), "src": s}
                                      for k, x, v, s in zip(sl["strike"], sl["k"], sl["iv"], sl["src"])]})
    near = out_slices[0]
    term = {}
    for label, days in (("30d", 30), ("60d", 60), ("90d", 90)):
        p = interp_params(params, days / 252.0)  # [工程口径] 恒定期限按 252 交易日折算
        term[label] = sigma_atm(p) if p else None
    fwd = []
    for a, b in zip(out_slices, out_slices[1:]):
        v = forward_iv(a["skew"]["atm_iv"], a["tau"], b["skew"]["atm_iv"], b["tau"])
        fwd.append({"from": a["expiry"], "to": b["expiry"], "sigma_fwd": v,
                    "status": "ok" if v is not None else "calendar_violation"})
    ev = _event_block(out_slices, events or [], now)
    return {
        "status": "ok", "spot": S, "computed_at": now.isoformat(),
        "slices": out_slices + [_slim(s) for s in slices if s["status"] != "ok"],
        "nearest": {"expiry": near["expiry"], "shear": shear(np.array([p["strike"] for p in near["points"]]),
                                                             np.array([p["iv"] for p in near["points"]]),
                                                             near["skew"]["atm_iv"]),
                    "liquidity": good[0]["liquidity"]},
        "term": {"atm_30d": term["30d"], "atm_60d": term["60d"], "atm_90d": term["90d"],
                 "contango_60_30": (term["60d"] - term["30d"]) if term["60d"] is not None and term["30d"] is not None else None},
        "forward_iv": fwd, "events": ev, "degradations": DEGRADATIONS,
    }


def _event_block(sl: list[dict], events: list[date], now: datetime) -> dict:
    today = now.astimezone(ET).date()
    upcoming = sorted(e for e in events if e > today)
    if not upcoming:
        return {"status": "unavailable", "detail": "未配置 EVENT_DATES"}
    ev = upcoming[0]
    out = []
    base = None
    for s in sl:
        exp = date.fromisoformat(s["expiry"])
        if exp < ev:
            base = s["skew"]["atm_iv"]
            continue
        if base is None:
            out.append({"expiry": s["expiry"], "status": "unavailable", "detail": "无不含事件的较近期限作 σ_base"})
            continue
        out.append({"expiry": s["expiry"], **event_vol(s["skew"]["atm_iv"], base, overnights(exp, now))})
    return {"status": "ok", "event_date": ev.isoformat(), "by_expiry": out}


def _slim(s: dict) -> dict:
    return {k: v for k, v in s.items() if k in ("expiry", "tau", "status", "forward", "dropped", "F", "liquidity")}
