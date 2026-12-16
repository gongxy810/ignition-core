"""规格 1.2 关键市场结构点位。纯函数，无 I/O；Greeks / 敞口 / 寻根 / 墙体复用 engine/exposures.py。

规格没有给出、由本项目定义的四处（接口 definitions 字段同文标明）：
- EM_1d：下一到期日 ATM 跨式按 √(405 / 剩余交易分钟) 折成 1 个交易日。当日到期的跨式随收盘归零，不代表 1 日区间。
- MomZ_B：最近 78 根 5m（1 个交易日）对数收益之和 ÷ (窗口内 5m 收益标准差 · √78)。
- ω_level(m)：默认全部 1，可配置。
- 只有负斜率零根（下正上负）时 Zero Gamma / VT 返回 None（D2），全部零根另在 roots 给出。
"""
from __future__ import annotations

import math
from collections import deque
from datetime import date, datetime

import numpy as np
from scipy.signal import find_peaks

from app.engine import exposures as ex
from app.engine.clock import MIN_PER_DAY, remaining_minutes
from app.engine.exposures import GRID_HI, GRID_LO, GRID_N, TAU_FLOOR, Chain, M

KAPPA_MIN_DAYS = 20
BARS_PER_DAY = 78              # 09:30–16:00 的 5m 根数
RHO_MIN = 0.50
BL_RANGE = 0.08                # x ∈ [0.92 S_A, 1.08 S_A]
BL_H = 0.0015                  # h = 0.0015 S_A
BL_N = 10
LEVEL_KEYS = ("CW", "PW", "ZG", "VT", "ABS", "GEX1", "GEX2", "GEX3")
_SQ2PI = math.sqrt(2.0 * math.pi)


def _num(x) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


# ---------------- Zero Gamma / Volatility Trigger ----------------
def _grid_dampening(grid, S, K, tau, r, q, iv, Q, kappa: float | None) -> np.ndarray:
    """网格一次算完：kappa=None → G_agg(S*)；否则 G_eff(S*)。公式同 exposures.g_agg / g_eff。"""
    x = grid[:, None]
    sig = iv[None, :] if kappa is None else np.clip(iv[None, :] - kappa * np.log(x / S), 0.05, 2.50)
    sq = np.sqrt(tau)[None, :]
    ssq = sig * sq
    d1 = (np.log(x / K[None, :]) + (r - q + 0.5 * sig * sig) * tau[None, :]) / ssq
    dpdf = np.exp(-q * tau)[None, :] * np.exp(-0.5 * d1 * d1) / _SQ2PI
    gamma = dpdf / (x * ssq)
    if kappa is None:
        return (gamma @ (Q * M)) * grid ** 2 * 0.01
    vanna = -dpdf * (d1 - ssq) / sig
    return ((gamma * 0.01 * x + vanna * (-0.01 * kappa)) @ (Q * M)) * grid


def extract_gamma_flip_and_vol_trigger(S_spot, strikes, tau, r, q, iv, is_call, q_dealer,
                                       kappa_spot_vol: float = ex.KAPPA_DEFAULT) -> tuple[dict, dict]:
    """[0.85S, 1.15S] 121 点扫描 + brentq(xtol=1e-4) → (Zero Gamma, Volatility Trigger)，各为
    {"value", "status", "roots"}。缺失 / 无效合约剔除；无根、输入无效都返回 value=None，不抛异常。"""
    bad = lambda s: {"value": None, "status": s, "roots": []}  # noqa: E731
    S, kap = _num(S_spot), _num(kappa_spot_vol)
    if S is None or S <= 0:
        return bad("invalid_spot"), bad("invalid_spot")
    K, t, sig, Q = (np.array(a, dtype=float) for a in np.broadcast_arrays(
        *(np.asarray(v, dtype=float) for v in (strikes, tau, iv, q_dealer))))
    call = np.broadcast_to(np.asarray(is_call, dtype=bool), K.shape)
    ok = np.isfinite(K) & (K > 0) & np.isfinite(t) & np.isfinite(sig) & (sig > 0) & np.isfinite(Q) & (Q != 0)
    if not ok.any():
        return bad("insufficient_sample"), bad("insufficient_sample")
    K, t, sig, Q, call = K[ok], np.maximum(t[ok], TAU_FLOOR), np.maximum(sig[ok], 1e-4), Q[ok], call[ok]
    n = len(K)
    ch = Chain(K, call, [], sig, np.zeros(n), np.zeros(n), np.zeros(n), np.zeros(n))
    grid = np.linspace(GRID_LO * S, GRID_HI * S, GRID_N)

    def solve(fn, k):
        try:
            return ex.find_root(fn, S, _grid_dampening(grid, S, K, t, r, q, sig, Q, k))
        except (ValueError, RuntimeError, FloatingPointError):
            return bad("numeric_error")
    zg = solve(lambda x: ex.g_agg(x, ch, Q, t, r, q), None)
    vt = bad("invalid_kappa") if kap is None else solve(lambda x: ex.g_eff(x, S, ch, Q, t, r, q, kap), kap)
    return zg, vt


def vt_discrete(strikes, gex, S) -> dict:
    """现价下方净负 GEX 最集中的行权价；先按 GEX < −$1M，没有合格的再退到任意负值（标明）。"""
    v = ex.vt_discrete(strikes, gex, S)
    if v is not None:
        return {"value": v, "status": "ok", "threshold_usd": ex.VT_DISCRETE_THRESHOLD}
    idx = np.flatnonzero((strikes < S) & (gex < 0))
    if not len(idx):
        return {"value": None, "status": "no_negative_gex_below_spot", "threshold_usd": None}
    return {"value": float(strikes[idx[np.argmin(gex[idx])]]), "status": "below_threshold", "threshold_usd": None}


# ---------------- κ 回归 ----------------
def kappa_regression(samples, *, default: float = ex.KAPPA_DEFAULT, min_days: int = KAPPA_MIN_DAYS) -> dict:
    """κ = −Cov(Δσ_ATM, ΔS/S) / Var(ΔS/S)。samples：[日, 时刻, 到期日, 现价, ATM IV]，按时间升序。
    只在同一天、同一到期日的相邻样本间取差（不跨夜、不跨换月）。天数不足 / κ ≤ 0 → 回退默认值并标明来源。"""
    ds, dv, days, prev = [], [], set(), None
    for s in samples:
        d, _, e, px, iv = s
        px, iv = _num(px), _num(iv)
        if px is None or iv is None or px <= 0 or iv <= 0:
            continue
        if prev is not None and prev[0] == d and prev[1] == e:
            ds.append(px / prev[2] - 1.0)
            dv.append(iv - prev[3])
            days.add(d)
        prev = (d, e, px, iv)
    out = {"value": float(default), "source": "default", "days": len(days), "need_days": min_days, "samples": len(ds)}
    if len(days) < min_days:
        return {**out, "reason": "insufficient_history"}
    x, y = np.array(ds), np.array(dv)
    var = float(np.var(x))
    if var <= 1e-16:
        return {**out, "reason": "zero_variance"}
    k = -float(np.mean((x - x.mean()) * (y - y.mean()))) / var
    if not (math.isfinite(k) and k > 0):
        return {**out, "reason": "non_positive", "regressed": _num(k)}
    return {**out, "value": k, "source": "regression_20d"}


def atm_iv(chain: Chain, S: float, day: date) -> tuple[date, float] | None:
    """day 之后最近到期日的 ATM IV：现价两侧行权价各取 Call/Put 均值，再按行权价线性插值。"""
    for e in sorted({e for e in chain.expiry if e > day}):
        m = np.array([x == e for x in chain.expiry]) & np.isfinite(chain.iv) & (chain.iv > 0)
        ks = np.unique(chain.strike[m])
        if len(ks) < 2 or not (ks[0] <= S <= ks[-1]):
            continue
        j = int(np.clip(np.searchsorted(ks, S), 1, len(ks) - 1))
        a, b = (float(np.mean(chain.iv[m & (chain.strike == k)])) for k in (ks[j - 1], ks[j]))
        return e, a + (b - a) * (S - ks[j - 1]) / (ks[j] - ks[j - 1])
    return None


# ---------------- EM_1d / Max Pain ----------------
def em_one_day(chain: Chain, S: float, now: datetime) -> dict:
    """1 日隐含波动幅度：下一到期日 ATM 跨式 · √(405 / 剩余交易分钟)，不放大不足 1 日的跨式。"""
    day = now.date()
    later = chain.take(np.array([e > day for e in chain.expiry], dtype=bool))
    em = ex.em_1d(later, S, day) if len(later) else {"value": None, "status": "unavailable"}
    if em["value"] is None:
        return em
    rem = remaining_minutes(date.fromisoformat(em["expiry"]), now)
    return {**em, "straddle": em["value"], "value": em["value"] * math.sqrt(MIN_PER_DAY / max(rem, MIN_PER_DAY))}


def max_pain_by_expiry(chain: Chain, day: date) -> dict:
    """每个到期日单独遍历：argmin_P Σ_K [OI_C·max(0,P−K) + OI_P·max(0,K−P)]·M。绝不跨到期日相加。
    nearest = 最近到期日，main = 总 OI 最大的到期日；某到期日 OI 全为 0 → 不给值。"""
    rows, exp = [], np.array(chain.expiry, dtype=object)
    for e in sorted({e for e in chain.expiry if e >= day}):
        m = (exp == e) & np.isfinite(chain.strike) & (chain.strike > 0) & np.isfinite(chain.oi) & (chain.oi > 0)
        if not m.any():
            rows.append({"expiry": e.isoformat(), "value": None, "oi": 0.0})
            continue
        K, oi, call = chain.strike[m], chain.oi[m], chain.is_call[m]
        P = np.unique(chain.strike[(exp == e) & np.isfinite(chain.strike) & (chain.strike > 0)])
        diff = P[:, None] - K[None, :]
        pay = (np.where(call[None, :], np.maximum(diff, 0.0), np.maximum(-diff, 0.0)) @ oi) * M
        j = int(np.argmin(pay))
        rows.append({"expiry": e.isoformat(), "value": float(P[j]), "oi": float(oi.sum()), "payoff_usd": float(pay[j])})
    good = [r for r in rows if r["value"] is not None]
    return {"nearest": good[0] if good else None, "main": max(good, key=lambda r: r["oi"]) if good else None,
            "by_expiry": rows, "status": "ok" if good else "insufficient_sample"}


# ---------------- 单标的汇总 ----------------
def compute_structure(clean: Chain, Q: np.ndarray, S: float, now: datetime, *, raw: Chain | None = None, r: float = 0.0,
                      q: float = 0.0, kappa: dict | None = None) -> dict:
    """clean = 已过 preprocess 的链，Q = 对应 Q̂；raw = 未过滤的链（Max Pain 要用该到期日全部持仓）。"""
    kappa = kappa or {"value": ex.KAPPA_DEFAULT, "source": "default"}
    day = now.date()
    mp = max_pain_by_expiry(raw if raw is not None else clean, day)
    if not len(clean) or not np.any(np.nan_to_num(Q)):
        return {"status": "insufficient_sample", "spot": S, "max_pain": mp}
    Q = np.nan_to_num(np.asarray(Q, dtype=float))
    tau = ex.taus(clean, now)
    zg, vt = extract_gamma_flip_and_vol_trigger(S, clean.strike, tau, r, q, clean.iv, clean.is_call, Q, kappa["value"])
    c = ex.compute_chain_exposures(S, clean.strike, tau, r, q, clean.iv, clean.is_call, Q, ln_max=None)
    ks, inv = np.unique(clean.strike, return_inverse=True)

    def by_strike(v, m=None):
        return np.bincount(inv if m is None else inv[m], weights=v if m is None else v[m], minlength=len(ks))
    g, call = c["gex_usd_1pct"], clean.is_call
    net = by_strike(g)
    w = ex.walls(ks, by_strike(g, call), by_strike(g, ~call))
    m0 = ex.zero_dte_mask(clean, now)
    if m0.any():
        w0 = ex.walls(ks, by_strike(g, m0 & call), by_strike(g, m0 & ~call))
        z = {"call_wall": w0["call_wall"], "put_wall": w0["put_wall"], "status": "ok"}
    else:
        z = {"call_wall": None, "put_wall": None, "status": "no_0dte"}
    em = em_one_day(clean, S, now)
    return {"status": "ok", "spot": S, "zero_gamma": zg, "vflip": ex.vflip(ks, net),
            "volatility_trigger": {**vt, "kappa": kappa}, "vt_discrete": vt_discrete(ks, net, S),
            "call_wall": w["call_wall"], "put_wall": w["put_wall"], "abs_gamma": w["abs_gamma"],
            "call_wall_0dte": z["call_wall"], "put_wall_0dte": z["put_wall"], "zero_dte_status": z["status"],
            "em_1d": em, "gex_levels": ex.gex_levels(ks, net, by_strike(c["dex_usd"]), S, em["value"]), "max_pain": mp}


def level_set(st: dict | None) -> dict[str, float]:
    """L_B = {CW, PW, ZeroGamma, VT, Abs, GEX 1..3}，缺的不放。"""
    if not st or st.get("status") != "ok":
        return {}
    gl = [x["strike"] for x in (st.get("gex_levels") or {}).get("levels") or []][:3]
    raw = {"CW": st.get("call_wall"), "PW": st.get("put_wall"), "ZG": (st.get("zero_gamma") or {}).get("value"),
           "VT": (st.get("volatility_trigger") or {}).get("value"), "ABS": st.get("abs_gamma"),
           **{f"GEX{i + 1}": k for i, k in enumerate(gl)}}
    return {k: v for k, x in raw.items() if (v := _num(x)) is not None and v > 0}


# ---------------- 跨资产 Blind Spots ----------------
def log_returns(closes: dict[int, float]) -> dict[int, float]:
    """5m 收盘（键 = 美东挂钟秒，分钟末）→ 同一天内相邻 5 分钟的对数收益；跨夜、缺口处不计。"""
    return {t: math.log(c / p) for t, c in closes.items()
            if (p := closes.get(t - 300)) and p > 0 and c > 0 and t // 86400 == (t - 300) // 86400}


def beta_rho(ra: dict[int, float], rb: dict[int, float], *, min_days: int = 5) -> dict:
    """β = Cov(r_A, r_B)/Var(r_B)，ρ = 相关系数；只用两边都有的时刻。"""
    ts = sorted(set(ra) & set(rb))
    days = len({t // 86400 for t in ts})
    if days < min_days or len(ts) < 2:
        return {"status": "insufficient_sample", "days": days, "samples": len(ts)}
    a, b = np.array([ra[t] for t in ts]), np.array([rb[t] for t in ts])
    va, vb = float(np.var(a)), float(np.var(b))
    if va <= 1e-18 or vb <= 1e-18:
        return {"status": "zero_variance", "days": days, "samples": len(ts)}
    cov = float(np.mean((a - a.mean()) * (b - b.mean())))
    return {"status": "ok", "beta": cov / vb, "rho": cov / math.sqrt(va * vb), "days": days, "samples": len(ts)}


def mom_z(rb: dict[int, float]) -> float | None:
    """本项目定义：最近 78 根 5m 收益之和 ÷ (窗口标准差 · √78)。样本不足 → None。"""
    ts = sorted(rb)
    if len(ts) < 2 * BARS_PER_DAY:
        return None
    v = np.array([rb[t] for t in ts])
    sd = float(v.std())
    return float(v[-BARS_PER_DAY:].sum() / (sd * math.sqrt(BARS_PER_DAY))) if sd > 0 else None


def blind_spots(S_a: float, assets: list[dict], *, weights: dict[str, float] | None = None, n: int = BL_N) -> dict:
    """assets：[{"asset", "spot", "beta", "rho", "mom_z", "levels": {键: 价}}]。
    L̂ = S_A[1 + β(L_B − S_B)/S_B]；W = ρ²(1 + 0.5|MomZ|)ω；D(x) = ΣW·exp(−(x−L̂)²/2h²)，h = 0.0015 S_A；
    取间距 > 2h 的局部峰值，按高度降序编号 BL 1–10。|ρ| < 0.50 的资产剔除。"""
    S = _num(S_a)
    out = {"status": "insufficient_sample", "levels": [], "assets": [], "bandwidth": None}
    if S is None or S <= 0:
        return out
    wl, pts = weights or {}, []
    for a in assets:
        sb, beta, rho, mz = (_num(a.get(k)) for k in ("spot", "beta", "rho", "mom_z"))
        row = {"asset": a.get("asset"), "beta": beta, "rho": rho, "mom_z": mz, "used": False}
        out["assets"].append(row)
        if sb is None or sb <= 0 or beta is None or rho is None:
            row["reason"] = "invalid_input"
            continue
        if abs(rho) < RHO_MIN:
            row["reason"] = "weak_correlation"
            continue
        base = rho * rho * (1.0 + 0.5 * abs(mz or 0.0))
        got = [(S * (1.0 + beta * (v - sb) / sb), base * float(wl.get(k, 1.0)), k, v)
               for k, x in (a.get("levels") or {}).items() if (v := _num(x)) is not None and v > 0]
        row["used"] = bool(got)
        if not got:
            row["reason"] = "no_levels"
        pts += [(p, w, a.get("asset"), k, v) for p, w, k, v in got if w > 0]
    h = BL_H * S
    out["bandwidth"] = h
    if not pts:
        return out
    P, W = np.array([p[0] for p in pts]), np.array([p[1] for p in pts])
    x = np.linspace((1 - BL_RANGE) * S, (1 + BL_RANGE) * S, 2135)   # 步长 ≈ h/20
    kern = W[None, :] * np.exp(-((x[:, None] - P[None, :]) ** 2) / (2 * h * h))
    D = kern.sum(axis=1)
    step = x[1] - x[0]
    peaks, _ = find_peaks(D, height=1e-6, distance=int(math.floor(2 * h / step)) + 1)
    for rank, j in enumerate(sorted(peaks, key=lambda i: -D[i])[:n], 1):
        src = sorted(((float(kern[j, i]), i) for i in range(len(pts)) if kern[j, i] >= 0.01 * D[j]), reverse=True)
        out["levels"].append({"rank": rank, "label": f"BL {rank}", "price": float(x[j]), "density": float(D[j]),
                              "sources": [{"asset": pts[i][2], "level": pts[i][3], "asset_price": pts[i][4],
                                           "mapped": float(P[i]), "weight": float(W[i]), "contribution": c}
                                          for c, i in src]})
    out["status"] = "ok" if out["levels"] else "empty"
    return out


# ---------------- 期货基差 ----------------
class RollingBasis:
    """Basis_t = Median_{60s}(P_fut − P_index)。add() 喂同一时刻的期货价与指数价；窗口内没有样本 → None。"""

    def __init__(self, window_s: float = 60.0):
        self.window_s, self._q = window_s, deque()

    def add(self, ts: float, futures_px, index_px) -> None:
        f, i = _num(futures_px), _num(index_px)
        if f is not None and i is not None and f > 0 and i > 0:
            self._q.append((float(ts), f - i))

    def value(self, now_ts: float) -> float | None:
        while self._q and self._q[0][0] < now_ts - self.window_s:
            self._q.popleft()
        v = [b for t, b in self._q if t <= now_ts]
        return float(np.median(v)) if v else None


def project_to_futures(level, basis, *, index_per_unit: float = 1.0) -> float | None:
    """点位 → 期货价：先换到指数点数（SPX=1；SPY 传当下的 SPX/SPY 实时比值，不用固定 10），再加滚动中位数基差。"""
    lv, b, k = _num(level), _num(basis), _num(index_per_unit)
    return None if lv is None or b is None or k is None or k <= 0 else lv * k + b
