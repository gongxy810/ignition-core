"""规格 3.1 盘中实时无套利曲面 / 规格 3.2 高阶衍生指标：docs/specs/module3-5-surface-signals.md §8。

全部为纯函数（numpy / scipy），由 services/vol_surface_service.py 的工作线程调用。与旧版 engine/surface.py 的关系：
公式相同的部分（eSSVI、Raw SVI、固定 Δ 不动点、RR/BF/Tilt/Flex）直接复用；这里补齐旧版降级的部分：
- 时钟：会话长度按标的取 405（SPX 等指数）或 390（个股 / ETF），半日市按实际收盘；尾盘 < 60 分钟 TailGuard；
- 托管除息现货 S_esc、r(T) 曲线、隐含远期、有效配对 < 3 时 q_HTB 向历史 EMA 收缩；
- 去美式化：Bjerksund-Stensland (2002) 定价核 + 有界区间寻根；
- 30 s 成交回归（txn）曲线与 Richness（工程近似）、恒定期限、事件方差双向换算、Ex-Event RV。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from functools import lru_cache

import numpy as np
from scipy.optimize import minimize
from scipy.special import ndtr

from app.engine import surface as sf
from app.engine.clock import _calendar, is_trading_day, pm_close_remaining
from app.engine.exposures import Chain
from app.timeutil import ET

OPEN_T = time(9, 30)
F_ON = 0.40
TAIL_MIN = 60.0             # 规格 3.1 Step 1：M_RTH,rem < 60 锁定 / 切换
FREEZE_MIN = 5.0            # 3.txt §2.2：休市或 mins_left < 5 → 冻结在最后有效 snapshot_at
XQ_IV_ABS_TOL = 0.03        # [工程口径] 交叉报价回退：供应商 IV 与邻点插值的绝对偏差上限（3 vol pt）
XQ_IV_REL_TOL = 0.15        # [工程口径] 及相对偏差上限
PAIR_LN_MAX, PAIR_DECAY, PAIR_EPS, MIN_PAIRS = 0.08, 10.0, 0.01, 3
REL_SPREAD_MAX = 0.80
MIN_POINTS = 5              # [工程口径] 少于 5 个虚值点不校准
IV_LO, IV_HI = 1e-4, 5.0
AM_SIG_LO = 0.03            # [工程口径] 美式核在更低的 σ 上数值不稳，视为无提前行权溢价
Q_EMA_ALPHA = 0.10          # [工程口径] q_HTB 历史 EMA 的平滑系数（原文未给）
SHEAR_MIN_DELTA = 0.05      # [工程口径] Shear 只看 |Δ| ≥ 0.05 的虚值合约：更远处 1 美分报价跳动会淹没信号
SMOOTH_S = 30.0
TXN_WINDOW_S = 30.0
TXN_MIN = 5                 # [工程口径] 一次成交回归至少 5 笔
TENORS_D = (7, 30, 60, 90)     # 日历日
FACTORS = ("tilt_call", "tilt_put", "richness_call", "richness_put", "flex", "shear",
           "liq_otm_call", "liq_otm_put", "liq_itm_call", "liq_itm_put")


# ---------------------------------------------------------------- 时钟（Step 1）
@lru_cache(maxsize=2048)
def _close_time(d: date) -> time:
    try:
        return _calendar().session_close(d.isoformat()).tz_convert(ET).time()
    except Exception:  # noqa: BLE001  超出日历范围
        return time(16, 0)


def day_minutes(d: date, session: int) -> float:
    """该日交易分钟数；半日市按实际收盘，指数期权再加 session − 390 分钟。休市 0。"""
    if not is_trading_day(d):
        return 0.0
    c = _close_time(d)
    return float(min((c.hour - 9) * 60 + c.minute - 30, 390) + session - 390)


def today_left(now: datetime, session: int, *, pm_0dte: bool = False) -> float:
    if pm_0dte:
        return pm_close_remaining(now)
    n = now.astimezone(ET)
    tot = day_minutes(n.date(), session)
    if tot <= 0:
        return 0.0
    used = (n - datetime.combine(n.date(), OPEN_T, ET)).total_seconds() / 60.0
    return float(min(max(tot - used, 0.0), tot))


def minutes_total(expiry: date, now: datetime, session: int) -> float:
    """M_RTH,tot：到 expiry 结算时刻的剩余交易分钟。"""
    today = now.astimezone(ET).date()
    if expiry < today:
        return 0.0
    tot, d = today_left(now, session), today + timedelta(days=1)
    while d <= expiry:
        tot += day_minutes(d, session)
        d += timedelta(days=1)
    return tot


def overnights(expiry: date, now: datetime) -> int:
    return sf.overnights(expiry, now)


def tau_0dte(m_rem: float, session: int) -> float:
    return max(m_rem, 1.0) / (252.0 * session)


def tau_eff(expiry: date, now: datetime, session: int, *, pm_0dte: bool = False) -> float:
    today = now.astimezone(ET).date()
    if expiry <= today:
        remaining = today_left(now, session, pm_0dte=pm_0dte) if expiry == today else 0.0
        return 0.0 if pm_0dte and remaining <= 0.0 else tau_0dte(remaining, session)
    return ((1.0 - F_ON) * minutes_total(expiry, now, session) / session + F_ON * overnights(expiry, now)) / 252.0


class TailGuard:
    """0DTE ATM 基准的尾盘保护：M_rem ≥ 60 用实时值并记住；< 60 锁定当日最后有效值；当日没有有效值 → 切到次日到期。"""

    def __init__(self):
        self.day: date | None = None
        self.last: float | None = None

    def update(self, day: date, m_rem: float, atm0: float | None, atm_next: float | None) -> dict:
        if day != self.day:
            self.day, self.last = day, None
        if m_rem >= TAIL_MIN:
            if atm0 is not None:
                self.last = atm0
            return {"mode": "live", "value": atm0}
        if self.last is not None:
            return {"mode": "locked", "value": self.last}
        return {"mode": "next_expiry", "value": atm_next}


# ---------------------------------------------------------------- 利率与分红
def parse_curve(txt: str, flat: float) -> list[tuple[float, float]]:
    """"30:0.037,90:0.036" → [(日历日, 利率)]；空串 = 平坦利率。"""
    pts = sorted((float(a), float(b)) for a, b in (x.split(":") for x in txt.split(",") if ":" in x))
    return pts or [(0.0, flat)]


def rate_at(curve: list[tuple[float, float]], days: float) -> float:
    return float(np.interp(days, [p[0] for p in curve], [p[1] for p in curve]))


@dataclass(frozen=True)
class Dividend:
    ex_date: date
    amount: float
    special: bool = False


def parse_dividends(txt: str) -> dict[str, list[Dividend]]:
    """"SPY:2026-12-18:1.99,ABC:2027-01-05:20:S" → {标的: [Dividend]}；第四段 S = 特别股息。"""
    out: dict[str, list[Dividend]] = {}
    for x in txt.split(","):
        p = [v.strip() for v in x.split(":")]
        if len(p) >= 3:
            out.setdefault(p[0].upper(), []).append(Dividend(date.fromisoformat(p[1]), float(p[2]), len(p) > 3 and p[3].upper() == "S"))
    return out


def escrowed_spot(S: float, divs: list[Dividend], expiry: date, now: datetime, curve, cash_usd: float = 12.50,
                  special_usd: float | None = 12.50) -> dict:
    """S_esc = S − Σ D_m e^{−r(t_m)(t_m−t)}（t 以日历年计）。按项目配置的每张合约美元门槛判断是否已补偿，避免重复扣减。"""
    today = now.astimezone(ET).date()
    pv, used, adjusted = 0.0, 0, 0
    for d in divs:
        if not (today < d.ex_date <= expiry):
            continue
        threshold = special_usd if d.special else cash_usd
        if not math.isfinite(d.amount) or d.amount <= 0:
            continue
        if threshold is not None and d.amount * 100 >= threshold:
            adjusted += 1
            continue
        days = (d.ex_date - today).days
        pv += d.amount * math.exp(-rate_at(curve, days) * days / 365.0)
        used += 1
    return {"s_esc": S - pv, "pv_div": pv, "n_div": used, "n_occ_adjusted": adjusted}


# ---------------------------------------------------------------- 欧式反解（向量化二分）
def iv_european(price, F, K, tau: float, is_call, r: float) -> np.ndarray:
    price, K = np.asarray(price, float), np.asarray(K, float)
    F = np.broadcast_to(np.asarray(F, float), K.shape)
    call = np.asarray(is_call, bool)
    df = math.exp(-r * tau)
    low = df * np.where(call, np.maximum(F - K, 0), np.maximum(K - F, 0))
    ok = np.isfinite(price) & (price > low + 1e-12) & (price < df * np.where(call, F, K))
    lo, hi = np.full(K.shape, IV_LO), np.full(K.shape, IV_HI)
    ok &= sf.b76_price(F, K, tau, lo, call, r) <= price
    ok &= sf.b76_price(F, K, tau, hi, call, r) >= price
    for _ in range(48):
        m = 0.5 * (lo + hi)
        up = sf.b76_price(F, K, tau, m, call, r) < price
        lo, hi = np.where(up, m, lo), np.where(up, hi, m)
    return np.where(ok, 0.5 * (lo + hi), np.nan)


# ---------------------------------------------------------------- Bjerksund-Stensland (2002)
_GX, _GW = np.polynomial.legendre.leggauss(24)
_T1 = 0.5 * (math.sqrt(5.0) - 1.0)


def bvn(a, b, rho: float) -> np.ndarray:
    """标准二元正态 CDF Φ2(a, b; ρ)，对 θ = asin ρ 的 Gauss-Legendre 积分。"""
    a, b = np.asarray(a, float)[..., None], np.asarray(b, float)[..., None]
    h = 0.5 * math.asin(rho)
    th = h * (_GX + 1.0)
    with np.errstate(under="ignore"):
        v = np.exp(-(a * a + b * b - 2.0 * a * b * np.sin(th)) / (2.0 * np.cos(th) ** 2))
    return ndtr(a[..., 0]) * ndtr(b[..., 0]) + h * (v * _GW).sum(axis=-1) / (2.0 * math.pi)  # 不用 @：小数组走多线程 BLAS，两个线程并发时互相空转


def _bs2002_call(S, X, T, r, b, v) -> np.ndarray:
    """美式看涨（b < r）。入参同形数组，T、v > 0；先按 X 归一化，避免幂溢出。"""
    s = S / X
    v2 = v * v
    beta = (0.5 - b / v2) + np.sqrt((b / v2 - 0.5) ** 2 + 2.0 * r / v2)
    binf = beta / (beta - 1.0)
    b0 = np.maximum(1.0, r / (r - b))
    t1 = _T1 * T
    sq1, sqT = v * np.sqrt(t1), v * np.sqrt(T)
    h = lambda t: -(b * t + 2.0 * v * np.sqrt(t)) / ((binf - b0) * b0)  # noqa: E731
    i1 = b0 + (binf - b0) * (1.0 - np.exp(h(t1)))
    i2 = b0 + (binf - b0) * (1.0 - np.exp(h(T)))
    a1, a2 = (i1 - 1.0) * i1 ** (-beta), (i2 - 1.0) * i2 ** (-beta)
    rho = math.sqrt(_T1)

    def phi(g, H, I):
        lam = (-r + g * b + 0.5 * g * (g - 1.0) * v2) * t1
        kap = 2.0 * b / v2 + (2.0 * g - 1.0)
        d = -(np.log(s / H) + (b + (g - 0.5) * v2) * t1) / sq1
        return np.exp(lam) * s ** g * (ndtr(d) - (I / s) ** kap * ndtr(d - 2.0 * np.log(I / s) / sq1))

    def ksi(g, H):
        m = b + (g - 0.5) * v2
        l1, l2 = np.log(s / i1), np.log(i2 * i2 / (s * i1))
        e1, e2, e3, e4 = (l1 + m * t1) / sq1, (l2 + m * t1) / sq1, (l1 - m * t1) / sq1, (l2 - m * t1) / sq1
        f1 = (np.log(s / H) + m * T) / sqT
        f2 = (np.log(i2 * i2 / (s * H)) + m * T) / sqT
        f3 = (np.log(i1 * i1 / (s * H)) + m * T) / sqT
        f4 = (np.log(s * i1 * i1 / (H * i2 * i2)) + m * T) / sqT
        lam = -r + g * b + 0.5 * g * (g - 1.0) * v2
        kap = 2.0 * b / v2 + (2.0 * g - 1.0)
        return np.exp(lam * T) * s ** g * (bvn(-e1, -f1, rho) - (i2 / s) ** kap * bvn(-e2, -f2, rho)
                                          - (i1 / s) ** kap * bvn(-e3, -f3, -rho) + (i1 / i2) ** kap * bvn(-e4, -f4, -rho))

    one = np.ones_like(s)
    c = (a2 * s ** beta - a2 * phi(beta, i2, i2) + phi(1.0, i2, i2) - phi(1.0, i1, i2) - phi(0.0, i2, i2) + phi(0.0, i1, i2)
         + a1 * phi(beta, i1, i2) - a1 * ksi(beta, i1) + ksi(1.0, i1) - ksi(1.0, one) - ksi(0.0, i1) + ksi(0.0, one))
    return X * np.where(s >= i2, s - 1.0, c)


def american_price(S: float, K, tau: float, sig, is_call, r: float, b: float) -> np.ndarray:
    """Bjerksund-Stensland (2002) 美式价，b = 持有成本（r − q_HTB）。看跌用对称变换 P(S,K,r,b) = C(K,S,r−b,−b)。
    以欧式价与即时行权价为下界；没有提前行权价值（看涨 b ≥ r、看跌 r ≤ 0）时即欧式价。"""
    K, call = np.asarray(K, float), np.asarray(is_call, bool)
    sig = np.broadcast_to(np.asarray(sig, float), K.shape)
    S_ = np.full(K.shape, float(S))
    F = S * math.exp(b * tau)
    eur = sf.b76_price(F, K, tau, sig, call, r)
    out = np.maximum(eur, np.where(call, S_ - K, K - S_))
    for side, rr, bb, s0, x0 in ((True, r, b, S_, K), (False, r - b, -b, K, S_)):
        m = (call == side) & (sig >= AM_SIG_LO)
        if not m.any() or not (rr > 1e-12 and bb < rr - 1e-12):
            continue
        with np.errstate(all="ignore"):
            px = _bs2002_call(s0[m], x0[m], np.full(int(m.sum()), tau), rr, bb, sig[m])
        bound = np.where(side, S, K[m])
        out[m] = np.where(np.isfinite(px) & (px <= bound), np.maximum(out[m], px), out[m])
    return np.maximum(out, 0.0)


def crr_price(S: float, K: float, tau: float, sig: float, is_call: bool, r: float, b: float, n: int = 1000) -> float:
    """CRR 二叉树美式价：只用于测试交叉核对。"""
    dt = tau / n
    u = math.exp(sig * math.sqrt(dt))
    p = (math.exp(b * dt) - 1 / u) / (u - 1 / u)
    df = math.exp(-r * dt)
    x = S * u ** np.arange(n, -n - 1, -2.0)
    sgn = 1.0 if is_call else -1.0
    v = np.maximum(sgn * (x - K), 0)
    for i in range(n - 1, -1, -1):
        x = x[:-1] / u
        v = np.maximum(df * (p * v[:-1] + (1 - p) * v[1:]), sgn * (x - K))
    return float(v[0])


def de_americanize(V, S_esc: float, K, tau: float, is_call, r: float, q: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """→ (σ*, V_EUR, σ_upper)。σ_upper 为直接当欧式反解的上界；在 [σ_lo, σ_upper] 上解 P_AM(σ*) − V_AM = 0（保区间的试位法 + 二分）。"""
    V, K, call = np.asarray(V, float), np.asarray(K, float), np.asarray(is_call, bool)
    b = r - q
    F = S_esc * math.exp(b * tau)
    up = iv_european(V, F, K, tau, call, r)
    sig = up.copy()
    ok = np.isfinite(up)
    f = lambda m, x: american_price(S_esc, K[m], tau, x, call[m], r, b) - V[m]  # noqa: E731
    if ok.any():
        hi = up[ok].copy()
        fhi = f(ok, hi)
        work = np.flatnonzero(ok)[fhi > 1e-7 * K[ok]]  # 提前行权溢价可忽略 → σ* = σ_upper
        if len(work):
            mask = np.zeros(K.shape, bool)
            mask[work] = True
            hi = up[mask].copy()
            lo = np.minimum(np.full(hi.shape, AM_SIG_LO), hi)
            flo, fhi = f(mask, lo), f(mask, hi)
            dead = flo > 0  # σ→0 仍高于市价：报价已贴近即时行权价值，反解无意义
            for i in range(40):
                with np.errstate(all="ignore"):
                    x = np.where(i % 3 == 2, 0.5 * (lo + hi), hi - fhi * (hi - lo) / (fhi - flo))
                x = np.where(np.isfinite(x) & (x > lo) & (x < hi), x, 0.5 * (lo + hi))
                fx = f(mask, x)
                neg = fx < 0
                lo, flo, hi, fhi = np.where(neg, x, lo), np.where(neg, fx, flo), np.where(neg, hi, x), np.where(neg, fhi, fx)
                if np.all((np.abs(fx) < 1e-8 * K[mask]) | (hi - lo < 1e-8) | dead):
                    break
            best = np.where(np.abs(flo) < np.abs(fhi), lo, hi)
            sig[mask] = np.where(dead, np.nan, best)
    eur = np.where(np.isfinite(sig), sf.b76_price(F, K, tau, np.where(np.isfinite(sig), sig, 0.2), call, r), np.nan)
    return sig, eur, up


# ---------------------------------------------------------------- 隐含远期（Step 2）
def implied_forward(K, mC, mP, sC, sP, S: float, s_esc: float, tau: float, r: float, q_ema: float | None = None) -> dict:
    """F_imp / q_HTB / R²。有效配对 < 3：q = (n/3)·q_样本 + (1 − n/3)·q_EMA（[工程口径] 收缩权重），F = S_esc·e^{(r−q)τ}。"""
    K, mC, mP, sC, sP = (np.asarray(x, float) for x in (K, mC, mP, sC, sP))
    lnm = np.abs(np.log(K / S)) if len(K) else np.zeros(0)
    m = lnm <= PAIR_LN_MAX
    n = int(m.sum())
    q = F = r2 = None
    if n:
        k, y = K[m], mC[m] - mP[m]
        w = np.exp(-PAIR_DECAY * lnm[m]) / (sC[m] + sP[m] + PAIR_EPS) ** 2
        F = float(np.sum(w * (k + math.exp(r * tau) * y)) / np.sum(w))
        if not math.isfinite(F) or F <= 0:
            return {"status": "invalid_forward", "pairs": n, "F": None, "q_htb": None, "r2": None, "shrunk": False}
        q = r - math.log(F / s_esc) / tau
        if n >= MIN_PAIRS:
            A = np.vstack([np.ones_like(k), k]).T
            coef, *_ = np.linalg.lstsq(A, y, rcond=None)
            tot = float(np.sum((y - y.mean()) ** 2))
            r2 = 1.0 - float(np.sum((y - A @ coef) ** 2)) / tot if tot > 0 else None
            return {"status": "ok", "pairs": n, "F": F, "q_htb": q, "r2": r2, "shrunk": False}
    if q_ema is None:
        return {"status": "insufficient_sample", "pairs": n, "F": None, "q_htb": None, "r2": None, "shrunk": False}
    a = n / MIN_PAIRS
    q = q_ema if q is None else a * q + (1 - a) * q_ema
    return {"status": "ok", "pairs": n, "F": s_esc * math.exp((r - q) * tau), "q_htb": q, "r2": None, "shrunk": True}


# ---------------------------------------------------------------- 单到期切片
@dataclass
class Ctx:
    """一次校准的标的级参数。"""
    session: int = 390
    american: bool = True
    curve: list = field(default_factory=lambda: [(0.0, 0.04)])
    dividends: list = field(default_factory=list)
    cash_usd: float = 12.50
    special_usd: float | None = 12.50
    q_ema: dict = field(default_factory=dict)   # 到期日 → q_HTB 历史 EMA
    pm_0dte: bool = False


def vendor_iv_filter(ks, ivs, cand, F: float, tau: float) -> np.ndarray:
    """交叉报价回退的供应商 IV 准入（3.txt §2.2）：只裁决候选点（cand=True），已验证点作为参照。
    1) 尺度：有限且 IV_LO < iv < IV_HI；
    2) 邻点离群：与左右邻点（按行权价线性插值）偏差 > max(3 vol pt, 15%) → 剔除（逐次剔最严重者）；端点候选需贴近唯一邻点；
    3) 蝶式：按 B76 重定价成 Call（未贴现），候选点处须满足凸性与单调递减，违规剔除（逐次剔最严重者）。
    返回与候选等长的接纳掩码（非候选位恒 False）。"""
    ks, ivs, cand = np.asarray(ks, float), np.asarray(ivs, float), np.asarray(cand, bool)
    order = np.argsort(ks, kind="stable")
    k, v, c = ks[order], ivs[order], cand[order]
    keep = np.isfinite(k) & np.isfinite(v) & (v > IV_LO) & (v < IV_HI)
    tol = lambda x: max(XQ_IV_ABS_TOL, XQ_IV_REL_TOL * abs(x))  # noqa: E731

    def worst_outlier():
        idx = np.flatnonzero(keep)
        worst, wi = 0.0, None
        for pos, i in enumerate(idx):
            if not c[i]:
                continue
            if 0 < pos < len(idx) - 1:
                a, b = idx[pos - 1], idx[pos + 1]
                w = (k[i] - k[a]) / (k[b] - k[a]) if k[b] > k[a] else 0.5
                ref = (1 - w) * v[a] + w * v[b]
            elif len(idx) > 1:
                ref = v[idx[1]] if pos == 0 else v[idx[-2]]
            else:
                ref = None
            if ref is None:
                dev = math.inf
            else:
                dev = abs(v[i] - ref) - tol(ref)
            if dev > 0 and dev > worst:
                worst, wi = dev, i
        return wi

    while (i := worst_outlier()) is not None:
        keep[i] = False

    def worst_fly():
        idx = np.flatnonzero(keep)
        if len(idx) < 3 or not (F > 0 and tau > 0):
            return None
        kk, vv = k[idx], v[idx]
        sd = vv * math.sqrt(tau)
        d1 = (np.log(F / kk) + 0.5 * sd * sd) / sd
        call = F * ndtr(d1) - kk * ndtr(d1 - sd)
        worst, wi = 0.0, None
        eps = 1e-9 * F
        for pos in range(len(idx)):
            i = idx[pos]
            if not c[i]:
                continue
            ex = 0.0
            if pos > 0 and call[pos] > call[pos - 1] + eps:                     # 单调递减
                ex = max(ex, call[pos] - call[pos - 1])
            if 0 < pos < len(idx) - 1:
                w = (kk[pos] - kk[pos - 1]) / (kk[pos + 1] - kk[pos - 1])
                interp = (1 - w) * call[pos - 1] + w * call[pos + 1]
                ex = max(ex, call[pos] - interp - eps)                          # 凸性
            if ex > worst:
                worst, wi = ex, i
        return wi

    while (i := worst_fly()) is not None:
        keep[i] = False
    out = np.zeros(len(ks), bool)
    out[order] = keep & c
    return out


def build_slice(chain: Chain, expiry: date, S: float, now: datetime, ctx: Ctx) -> dict:
    m = np.array([e == expiry for e in chain.expiry], bool)
    today = now.astimezone(ET).date()
    dte = (expiry - today).days
    tau, r = tau_eff(expiry, now, ctx.session, pm_0dte=ctx.pm_0dte), rate_at(ctx.curve, dte)
    base = {"expiry": expiry.isoformat(), "dte": dte, "tau": tau, "r": r, "spot": S}
    if not m.any() or (expiry == today and today_left(now, ctx.session, pm_0dte=ctx.pm_0dte) <= 0):
        return {**base, "status": "unavailable", "detail": "无报价或已结算"}
    K, call, bid, ask = chain.strike[m], chain.is_call[m].astype(bool), chain.bid[m], chain.ask[m]
    mid = 0.5 * (bid + ask)
    with np.errstate(all="ignore"):
        rel = np.where(mid > 0, (ask - bid) / mid, np.inf)
    n_bid0 = int((~(bid > 0)).sum())
    ok = (bid > 0) & (ask >= bid) & (rel <= REL_SPREAD_MAX)
    dropped = {"bid0": n_bid0, "wide": int(((bid > 0) & ~ok).sum())}
    esc = escrowed_spot(S, ctx.dividends, expiry, now, ctx.curve, ctx.cash_usd, ctx.special_usd)
    s_esc = esc["s_esc"]
    strikes = np.unique(K)
    at = lambda c: np.array([next(iter(np.flatnonzero((K == k) & (call == c))), -1) for k in strikes], int)  # noqa: E731
    ic, ip = at(True), at(False)
    good = lambda ix: (ix >= 0) & ok[ix]  # noqa: E731
    both = good(ic) & good(ip)
    jc, jp = ic[both], ip[both]
    fw = implied_forward(strikes[both], mid[jc], mid[jp], (ask - bid)[jc], (ask - bid)[jp], S, s_esc, tau, r, ctx.q_ema.get(expiry.isoformat()))
    out = {**base, "forward": fw, "escrow": esc, "dropped": dropped}
    if fw["status"] == "invalid_forward":
        return {**out, "status": "invalid_forward", "detail": "隐含远期非有限或非正"}
    if fw["status"] != "ok":
        return {**out, "status": "insufficient_sample", "detail": "近平值有效配对不足 3 组，且没有历史借券率"}
    F, q = fw["F"], fw["q_htb"]
    df = math.exp(-r * tau)
    floor = df * np.where(call, np.maximum(F - K, 0), np.maximum(K - F, 0))
    if ctx.american:
        floor = np.maximum(floor, np.where(call, s_esc - K, K - s_esc))
    below = ok & (mid < floor)
    ok &= ~below
    dropped["below_intrinsic"] = int(below.sum())
    sig, sb, sa = (np.full(len(K), np.nan) for _ in range(3))
    eep = np.zeros(len(K))
    ix = np.flatnonzero(ok)
    if len(ix):
        if ctx.american:
            sig[ix], eur, upper = de_americanize(mid[ix], s_esc, K[ix], tau, call[ix], r, q)
            eep[ix] = np.where(np.isfinite(eur), mid[ix] - eur, 0.0)
            out["deam"] = {"applied": True, "max_shift": float(np.nanmax(upper - sig[ix])) if np.isfinite(sig[ix]).any() else None,
                           "max_eep": float(np.max(eep[ix]))}
        else:
            sig[ix] = iv_european(mid[ix], F, K[ix], tau, call[ix], r)
            out["deam"] = {"applied": False}
        # 买 / 卖价 IV：沿用中间价解出的提前行权溢价，再按欧式反解（展示用）
        sb[ix] = iv_european(bid[ix] - eep[ix], F, K[ix], tau, call[ix], r)
        sa[ix] = iv_european(ask[ix] - eep[ix], F, K[ix], tau, call[ix], r)
    # 交叉报价（bid > ask）：不反解畸变 IV，回退到经邻点离群 + 蝶式筛查的供应商 implied_vol_pct
    src_x = np.zeros(len(K), bool)
    with np.errstate(invalid="ignore"):
        crossed = np.isfinite(bid) & np.isfinite(ask) & (bid > ask)
    dropped["crossed"] = int(crossed.sum())
    if crossed.any():
        viv = np.asarray(chain.iv[m], float)
        otm = call == (K >= F)
        cand = crossed & otm & ~np.isfinite(sig) & np.isfinite(viv)
        ref = otm & np.isfinite(sig)
        use = cand | ref
        if cand.any():
            sel = np.flatnonzero(use)
            acc = vendor_iv_filter(K[sel], np.where(cand, viv, sig)[sel], cand[sel], F, tau)
            ok_i = sel[acc]
            sig[ok_i] = viv[ok_i]
            src_x[ok_i] = True
            out["crossed_fallback"] = {"candidates": int(cand.sum()), "accepted": int(len(ok_i)),
                                       "rejected": int(cand.sum() - len(ok_i)), "source": "vendor_implied_vol_pct"}
    fin = np.isfinite(sig)
    has = lambda ix_: (ix_ >= 0) & fin[ix_]  # noqa: E731
    hc, hp = has(ic), has(ip)
    live = np.flatnonzero(hc | hp)
    if not len(live):
        return {**out, "status": "insufficient_sample", "detail": "没有可反解的报价"}
    i_atm = live[np.argmin(np.abs(strikes[live] - F))]
    pts = []
    for j in live:
        k = strikes[j]
        if j == i_atm and hc[j] and hp[j]:
            pts.append((k, 0.5 * (sig[ic[j]] + sig[ip[j]]), "avg"))
        elif k < F and hp[j]:
            pts.append((k, sig[ip[j]], "put_vendor_xq" if src_x[ip[j]] else "put"))
        elif k >= F and hc[j]:
            pts.append((k, sig[ic[j]], "call_vendor_xq" if src_x[ic[j]] else "call"))
    nn = lambda a, i: None if i < 0 or not np.isfinite(a[i]) else round(float(a[i]), 5)  # noqa: E731
    quotes = [{"strike": float(strikes[j]), "cb": nn(sb, ic[j]), "ca": nn(sa, ic[j]), "pb": nn(sb, ip[j]), "pa": nn(sa, ip[j])} for j in live]
    out.update(F=F, quotes=quotes, eep={(float(K[i]), bool(call[i])): float(eep[i]) for i in ix if eep[i] > 1e-6},
               liquidity=sf.liquidity_score(K, call, bid, ask, None if chain.bid_sz is None else chain.bid_sz[m],
                                            None if chain.ask_sz is None else chain.ask_sz[m], F))
    if len(pts) < MIN_POINTS:
        out["observations"] = [{"strike": float(k), "iv": float(iv)} for k, iv, _ in pts]
        return {**out, "status": "insufficient_sample", "detail": f"虚值有效报价 {len(pts)} 个，少于 {MIN_POINTS} 个"}
    ks, iv = np.array([p[0] for p in pts]), np.array([p[1] for p in pts])
    lk = np.log(ks / F)
    return {**out, "status": "ok", "strike": ks, "iv": iv, "src": [p[2] for p in pts], "k": lk, "w_mkt": iv * iv * tau,
            "vega": sf.b76_vega(F, ks, tau, iv, r)}


# ---------------------------------------------------------------- 无套利核验（Step 3）
def durrleman_min(p: dict, span: float = 6.0) -> float:
    """蝴蝶无套利：Durrleman g(k) 在 ±span 个平值标准差网格上的最小值，≥ 0 即密度非负。"""
    th, rh, ps = p["theta"], p["rho"], p["psi"]
    k = np.linspace(-span, span, 241) * math.sqrt(max(th, 1e-12))
    u = ps * k + rh * th
    rt = np.sqrt(u * u + (1 - rh * rh) * th * th)
    w = 0.5 * (th + rh * ps * k + rt)
    w1 = 0.5 * (rh * ps + ps * u / rt)
    w2 = 0.5 * ps * ps * (1 - rh * rh) * th * th / rt ** 3
    g = (1 - k * w1 / (2 * w)) ** 2 - w1 * w1 / 4 * (1 / w + 0.25) + w2 / 2
    return float(np.min(g))


def calendar_min(a: dict, b: dict) -> float:
    """日历无套利：w_b(k) − w_a(k) 在公共网格上的最小值（近 a、远 b），≥ 0。"""
    k = np.linspace(-6, 6, 241) * math.sqrt(max(b["theta"], 1e-12))
    return float(np.min(sf.essvi_w(k, b["theta"], b["rho"], b["psi"]) - sf.essvi_w(k, a["theta"], a["rho"], a["psi"])))


def _refit_calendar(sl: dict, prev: dict) -> dict:
    """[工程口径] 原文的日历约束（θ、ψ 单调 + |Δ(ρψ)| ≤ Δψ）只是必要条件：θ 贴着下界而 ρψ 不同时，两条总方差曲线仍会在平值附近相交。
    这时带逐点约束 w(k) ≥ w_prev(k) 重新拟合；求解失败退回 (max(θ*, θ_prev), ρ_prev, ψ_prev)，w 对 θ 单调，必然可行。"""
    k, w, v = sl["k"], sl["w_mkt"], sl["vega"]
    scale = 1.0 / (float(np.sum(v)) * float(np.mean(w)) ** 2 + 1e-300)
    th0 = max(float(w[int(np.argmin(np.abs(k)))]), prev["theta"])
    x0 = np.array([th0, prev["rho"], prev["psi"]])
    g = np.linspace(-6, 6, 61) * math.sqrt(th0)
    wp, u = sf.essvi_w(g, prev["theta"], prev["rho"], prev["psi"]), 1.0 / prev["theta"]
    cons = [{"type": "ineq", "fun": lambda p: (sf.essvi_w(g, *p) - wp) * u},
            {"type": "ineq", "fun": lambda p: (p[2] - prev["psi"]) - abs(p[1] * p[2] - prev["rho"] * prev["psi"])},
            {"type": "ineq", "fun": lambda p: 4.0 / (1.0 + abs(p[1])) - p[2] - 1e-5},
            {"type": "ineq", "fun": lambda p: 4.0 * p[0] / (1.0 + abs(p[1])) - p[2] ** 2}]
    res = minimize(lambda p: scale * np.sum(v * (w - sf.essvi_w(k, *p)) ** 2), x0, method="SLSQP", constraints=cons,
                   bounds=[(prev["theta"], 5.0), (-0.995, 0.995), (prev["psi"], 3.99)], options={"ftol": 1e-9, "maxiter": 200})
    for x, ok in ((res.x, bool(res.success)), (x0, False)):
        p = {"tau": sl["tau"], "theta": float(x[0]), "rho": float(x[1]), "psi": float(x[2]), "success": ok}
        if np.all(np.isfinite(x)) and calendar_min(prev, p) >= -1e-8 and durrleman_min(p) >= 0:
            return p
    return p


def fit_surface(slices: list[dict]) -> list[dict]:
    """原文序贯校准，再逐期限核对日历无套利；只有真的相交才重拟合该期限。"""
    out: list[dict] = []
    for s, p in zip(slices, sf.calibrate_arbitrage_free_essvi(slices)):
        p = {**p, "tau": s["tau"]}
        out.append(_refit_calendar(s, out[-1]) if out and calendar_min(out[-1], p) < -1e-8 else p)
    return out


def arb_report(params: list[dict], slices: list[dict]) -> dict:
    """总方差单调性与 IV 倒挂分开报：倒挂（σ 近高远低）是正常期限结构，只有市场总方差 θ 下降才由优化器修复。"""
    rows = []
    for i, p in enumerate(params):
        r = {"expiry": slices[i]["expiry"], "butterfly_min": durrleman_min(p), "calendar_min": None, "iv_inverted": False, "theta_repaired": False}
        if i:
            j0, j1 = (int(np.argmin(np.abs(s["k"]))) for s in (slices[i - 1], slices[i]))
            t0, t1 = float(slices[i - 1]["w_mkt"][j0]), float(slices[i]["w_mkt"][j1])
            r.update(calendar_min=calendar_min(params[i - 1], p), theta_repaired=t1 < t0,
                     iv_inverted=t1 / slices[i]["tau"] < t0 / slices[i - 1]["tau"])
        rows.append(r)
    ok = all(r["butterfly_min"] >= -1e-6 and (r["calendar_min"] is None or r["calendar_min"] >= -1e-7) for r in rows)
    return {"ok": ok, "by_expiry": rows}


# ---------------------------------------------------------------- 曲面主入口
def calibrate(chain: Chain, S: float, now: datetime, ctx: Ctx, *, raw_svi: bool = True) -> dict:
    today = now.astimezone(ET).date()
    built = [build_slice(chain, e, S, now, ctx) for e in sorted({e for e in chain.expiry if e >= today})]
    return _fit_slices(built, S, raw_svi)


def calibrate_replay(chain: Chain, S: float, now: datetime, ctx: Ctx) -> dict:
    """仅历史数据：逐期限先走原校准。异步成交不是同时刻盘口，不参与平价回归。

    meta 中的 price / mid 与合约等长；历史 IV 已转为小数。没有同步平价时用
    S_esc·exp(rτ) 作虚实度参考，不将此模型远期或借券率假设冒充观测值。
    """
    today = now.astimezone(ET).date()
    built = []
    if math.isfinite(S) and S > 0:
        for e in sorted({d for d in chain.expiry if d >= today}):
            if e == today and today_left(now, ctx.session, pm_0dte=ctx.pm_0dte) <= 0:
                continue
            sl = build_slice(chain, e, S, now, ctx)
            if sl["status"] not in ("ok", "invalid_forward"):
                sl = _historical_slice(chain, e, S, now, ctx, sl) or sl
            built.append(sl)
    result = _fit_slices(built, S, False)
    for sl, raw in zip(result["slices"], result["raw"]):
        if "observations" in raw:
            sl.update(observations=raw["observations"], degraded_mode=True, degraded_reason=raw["reason"], method=raw["method"])
    degraded = [s for s in result["slices"] if s.get("degraded_mode")]
    result.update(degraded_mode=bool(degraded), degraded_reason=degraded[0]["degraded_reason"] if degraded else None)
    return result


def _historical_slice(chain: Chain, expiry: date, S: float, now: datetime, ctx: Ctx, strict: dict) -> dict | None:
    ix = np.array([e == expiry for e in chain.expiry])
    K, call = chain.strike[ix], chain.is_call[ix].astype(bool)
    tau, r = strict["tau"], strict["r"]
    esc = escrowed_spot(S, ctx.dividends, expiry, now, ctx.curve, ctx.cash_usd, ctx.special_usd)
    F = esc["s_esc"] * math.exp(r * tau)
    if not math.isfinite(F) or F <= 0:
        return None
    bid, ask = chain.bid[ix], chain.ask[ix]
    two = (bid > 0) & (ask >= bid) & np.isfinite(ask)
    mid = np.where(two & ((ask - bid) <= REL_SPREAD_MAX * (ask + bid) / 2), (bid + ask) / 2, np.nan)
    def field(key):
        return np.asarray(chain.meta[key], float)[ix] if key in chain.meta else np.full(len(K), np.nan)
    explicit, price = field("mid"), field("price")
    mid = np.where(np.isfinite(explicit) & (explicit > 0), explicit, mid)
    px = np.where(mid > 0, mid, price)
    valid = np.isfinite(K) & (K > 0) & (np.abs(K / F - 1) <= 0.5)
    iv = np.full(len(K), np.nan)
    use = valid & np.isfinite(px) & (px > 0)
    if use.any():
        iv[use] = iv_european(px[use], F, K[use], tau, call[use], r)
    kind = np.where(np.isfinite(iv), np.where(mid > 0, "mid", "trade"), "iv")
    iv = np.where(np.isfinite(iv), iv, chain.iv[ix])
    valid &= np.isfinite(iv) & (iv > IV_LO) & (iv < IV_HI)
    # 先选同口径的虚值中价。只有样本不够才扩展到成交价、独立历史 IV、实值侧。
    # 避免把深度实值的零时间价值或供应商外翼 IV 与流动性充足的中价混拟。
    otm = valid & (call == (K >= F))
    for mask in (otm & (kind == 'mid'), otm & (kind != 'iv'), otm):
        if len(np.unique(K[mask])) >= MIN_POINTS:
            valid = mask
            break
    # 每个行权价只保留一个观测。
    chosen = {}
    for i in np.flatnonzero(valid):
        if K[i] not in chosen or call[i] == (K[i] >= F):
            chosen[K[i]] = i
    take = [chosen[k] for k in sorted(chosen)]
    if len(take) < MIN_POINTS:
        if len(take) >= 3 and not strict.get('observations'):
            return {**strict, 'F': F, 'degraded_mode': True, 'degraded_reason': 'no_nbbo_quotes',
                    'observations': [{'strike': float(K[i]), 'iv': float(iv[i])} for i in take]}
        return None
    ks, sig = K[take], iv[take]
    vega = sf.b76_vega(F, ks, tau, sig, r)
    if not np.isfinite(vega).all() or np.count_nonzero(vega > 1e-9) < MIN_POINTS:
        return None
    methods = sorted(set(kind[take].tolist()))
    return {**strict, "status": "ok", "F": F, "escrow": esc, "eep": {}, "deam": {"applied": False},
            "forward": {"status": "unavailable", "F": None, "q_htb": None, "r2": None, "shrunk": False,
                        "pairs": (strict.get("forward") or {}).get("pairs", 0)},
            "liquidity": {"status": "unavailable"}, "quotes": [], "method": methods,
            "reason": "insufficient_nbbo_pairs" if two.any() else "no_nbbo_quotes",
            "observations": [{"strike": float(K[i]), "iv": float(iv[i]), "kind": str(kind[i])} for i in take],
            "strike": ks, "iv": sig, "k": np.log(ks / F), "w_mkt": sig ** 2 * tau, "vega": vega}


def _fit_slices(built: list[dict], S: float, raw_svi: bool) -> dict:
    good = [s for s in built if s["status"] == "ok"]
    bad = [{k: s.get(k) for k in ("expiry", "dte", "tau", "status", "detail", "forward", "dropped", "F", "r", "observations", "degraded_mode", "degraded_reason")} for s in built if s["status"] != "ok"]
    if not good:
        status = "invalid_forward" if any(s["status"] == "invalid_forward" for s in bad) else "insufficient_sample"
        return {"status": status, "spot": S, "slices": [], "skipped": bad, "params": [], "raw": []}
    params = fit_surface(good)
    arb = arb_report(params, good)
    if not arb["ok"]:
        return {"status": "unavailable", "spot": S, "slices": [], "skipped": bad,
                "params": [], "raw": [], "arb": arb}
    out = []
    for s, p in zip(good, params):
        fit = np.sqrt(np.maximum(sf.essvi_w(s["k"], p["theta"], p["rho"], p["psi"]), 0) / s["tau"])
        vw = s["vega"] / max(float(np.sum(s["vega"])), 1e-12)
        out.append({"expiry": s["expiry"], "dte": s["dte"], "tau": s["tau"], "r": s["r"], "F": s["F"], "forward": s["forward"],
                    "escrow": s["escrow"], "dropped": s["dropped"], "deam": s["deam"], "points": len(s["k"]),
                    "essvi": {k: p[k] for k in ("theta", "rho", "psi", "success")}, "rmse_iv": float(np.sqrt(np.sum(vw * (fit - s["iv"]) ** 2))),
                    "svi_raw": sf.fit_raw_svi(s["k"], s["w_mkt"], s["vega"]) if raw_svi else None,
                    "observations": [{"strike": float(x), "iv": float(y)} for x, y in zip(s["strike"], s["iv"])],
                    "quotes": s["quotes"], "skew": metrics(p), "liquidity": s["liquidity"], "shear": shear(s, p)})
    return {"status": "ok", "spot": S, "slices": out, "skipped": bad, "params": params, "raw": good, "arb": arb}


def metrics(p: dict, *, normalized: bool = True) -> dict:
    """九点固定 Δ、RR25 / BF25、ATM 归一化、Tilt、Flex；附 ±0.15Δ 的 k，供成交回归用。"""
    m = sf.skew_metrics(p)
    return {"atm_iv": m["atm_iv"], "rr25": m["rr25"], "bf25": m["bf25"], "iv_25c": m["iv_25c"], "iv_25p": m["iv_25p"],
            **(sf.normalized_skew(m) if normalized else {}),
            "tilt_call": m["tilt_call_quote"], "tilt_put": m["tilt_put_quote"], "flex": m["flex"],
            "grid": [{**g, "ratio": n["ratio"]} for g, n in zip(m["grid"], m["normalized"])],
            "k15c": sf.k_for_delta(p, 0.15), "k15p": sf.k_for_delta(p, -0.15)}


def shear(s: dict, p: dict) -> float | None:
    w = np.maximum(s["w_mkt"], 1e-12)
    d1 = (-s["k"] + 0.5 * w) / np.sqrt(w)
    keep = np.where(s["k"] >= 0, ndtr(d1), ndtr(-d1)) >= SHEAR_MIN_DELTA
    return sf.shear(s["strike"][keep], s["iv"][keep], sf.sigma_atm(p))


def at_tau(params: list[dict], tau: float) -> dict | None:
    return sf.interp_params(params, tau)


def tau_calendar(days: int, now: datetime, session: int) -> float:
    """恒定期限 n 个日历日（≈ 原文 30d 对应 20 个交易日的 RV）→ τ_eff。"""
    return tau_eff(now.astimezone(ET).date() + timedelta(days=days), now, session)


def term_structure(params: list[dict], slices: list[dict], now: datetime, session: int) -> dict:
    tenors = {}
    for d in TENORS_D:
        tau = tau_calendar(d, now, session)
        constant = d in (7, 30)
        p = sf.interp_total_variance(params, tau) if constant else at_tau(params, tau)
        tenors[f"{d}d"] = None if p is None else {"tau": p["tau"], **metrics(p, normalized=constant)}
    iv = lambda k: None if tenors[k] is None else tenors[k]["atm_iv"]  # noqa: E731
    c = iv("60d") - iv("30d") if iv("60d") is not None and iv("30d") is not None else None
    fwd = []
    for a, b in zip(slices, slices[1:]):
        v = sf.forward_iv(a["skew"]["atm_iv"], a["tau"], b["skew"]["atm_iv"], b["tau"])
        fwd.append({"from": a["expiry"], "to": b["expiry"], "sigma_fwd": v})
    return {"tenors": tenors, "contango_60_30": c, "forward_iv": fwd}


def cone_iv(params: list[dict]) -> dict[str, float | None]:
    """波动率锥上的恒定期限 ATM IV：n 个交易日 → τ = n/252；超出已校准区间为 None。"""
    out = {}
    for n in (5, 10, 20, 30, 60, 90):
        p = at_tau(params, n / 252.0)
        out[f"{n}d"] = None if p is None else sf.sigma_atm(p)
    return out


# ---------------------------------------------------------------- 30 s 成交回归与 Richness（工程近似）
def txn_fit(trades: list[dict], s: dict, p: dict) -> dict:
    """[工程近似] 近 30 s 成交反解 IV 相对报价曲面的残差，按 张数 × Vega 加权回归 δσ = a + b₋·min(k,0) + b₊·max(k,0)；
    Tilt_txn 用 σ_quote + δσ 在同一 ±0.15Δ 虚实度求值。只用虚值成交；某一翼不足 2 个行权价则该翼不给值。
    trades: [{strike, is_call, price, size, spot}]；s 为 build_slice 结果。"""
    F, tau, S = s["F"], s["tau"], s["spot"]
    none = {"status": "insufficient_sample", "n": 0, "tilt_call": None, "tilt_put": None, "richness_call": None, "richness_put": None}
    rows = []
    for t in trades:
        f = F * (t["spot"] / S if t.get("spot") else 1.0)
        if t["is_call"] == (t["strike"] >= f):
            rows.append((t["price"] - s["eep"].get((t["strike"], t["is_call"]), 0.0), f, t["strike"], t["is_call"], t["size"]))
    if len(rows) < TXN_MIN:
        return {**none, "n": len(rows)}
    px, f, K, c, sz = (np.array(x) for x in zip(*rows))
    iv = iv_european(px, f, K, tau, c, s["r"])
    ok = np.isfinite(iv)
    if ok.sum() < TXN_MIN:
        return {**none, "n": int(ok.sum())}
    k, iv, K, sz, f = np.log(K / f)[ok], iv[ok], K[ok], sz[ok], f[ok]
    sig = lambda x: np.sqrt(np.maximum(sf.essvi_w(x, p["theta"], p["rho"], p["psi"]), 0) / tau)  # noqa: E731
    res = iv - sig(k)
    w = np.sqrt(sz * sf.b76_vega(f, K, tau, iv, s["r"]))
    wings = {"call": len(set(K[k > 0])) >= 2, "put": len(set(K[k < 0])) >= 2}
    cols = [np.ones_like(k)] + [np.maximum(k, 0)] * wings["call"] + [np.minimum(k, 0)] * wings["put"]
    coef, *_ = np.linalg.lstsq(np.vstack(cols).T * w[:, None], res * w, rcond=None)
    coef = list(coef)
    a = coef.pop(0)
    bc, bp = (coef.pop(0) if wings["call"] else None), (coef.pop(0) if wings["put"] else None)
    m = metrics(p)
    atm = m["atm_iv"] + a
    out = {**none, "status": "ok", "n": len(k), "atm_txn": float(atm)}
    if atm > 0 and bc is not None and m["k15c"] is not None:
        out["tilt_call"] = float((sig(m["k15c"]) + a + bc * m["k15c"]) / atm - 1)
        out["richness_call"] = out["tilt_call"] - m["tilt_call"]
    if atm > 0 and bp is not None and m["k15p"] is not None:
        out["tilt_put"] = float(-((sig(m["k15p"]) + a + bp * m["k15p"]) / atm - 1))
        out["richness_put"] = m["tilt_put"] - out["tilt_put"]
    return out


def micro_factors(m: dict, shear_v: float | None, liq: dict, txn: dict | None) -> dict[str, float | None]:
    t, lq = txn or {}, liq if liq.get("status") == "ok" else {}
    return {"tilt_call": m["tilt_call"], "tilt_put": m["tilt_put"], "flex": m["flex"], "shear": shear_v,
            "richness_call": t.get("richness_call"), "richness_put": t.get("richness_put"),
            **{f"liq_{k}": lq.get(k) for k in ("otm_call", "otm_put", "itm_call", "itm_put")}}


class Smoother:
    """30 秒滚动均值：每个因子各自对窗口内非空样本取平均。"""

    def __init__(self, window_s: float = SMOOTH_S):
        self.w = window_s
        self.buf: list[tuple[float, dict]] = []

    def push(self, ts: float, v: dict) -> dict:
        self.buf.append((ts, v))
        while self.buf and self.buf[0][0] <= ts - self.w:
            self.buf.pop(0)
        out = {}
        for k in v:
            xs = [x[k] for _, x in self.buf if x.get(k) is not None]
            out[k] = sum(xs) / len(xs) if xs else None
        return out


# ---------------------------------------------------------------- 季节性（13 个半小时段）
def half_hour(minute_of_day: int) -> int | None:
    """挂钟分钟（570 = 09:30）→ 0..12；盘外 None。分钟末标注，16:00 归最后一段。"""
    return min((max(minute_of_day, 571) - 571) // 30, 12) if 570 <= minute_of_day <= 960 else None


def seasonality(days: list[dict[int, dict]], key: str, window: int) -> dict:
    """days：旧 → 新，每日 {半小时段: {因子: 当段均值}}。取最近 window 日的均值与样本标准差；某段不足 2 日则不给 σ。"""
    use = days[-window:]
    rows = []
    for b in range(13):
        xs = [d[b][key] for d in use if b in d and d[b].get(key) is not None]
        rows.append({"bucket": b, "n": len(xs), "mean": float(np.mean(xs)) if xs else None, "sd": float(np.std(xs, ddof=1)) if len(xs) >= 2 else None})
    return {"window": window, "days": len(use), "status": "ok" if len(use) >= window else "insufficient_sample", "buckets": rows}


# ---------------------------------------------------------------- 事件方差（3.2 §3.3）
@dataclass(frozen=True)
class Event:
    day: date            # 公布日
    timing: str = "DMH"  # BMO 盘前 | DMH 盘中 | AMC 盘后
    name: str = ""

    @property
    def effective(self) -> date:
        """BMO / 盘中：当日；AMC：下一交易日。"""
        d = self.day
        if self.timing == "AMC":
            d += timedelta(days=1)
        while not is_trading_day(d):
            d += timedelta(days=1)
        return d


def parse_events(txt: str) -> dict[str, list[Event]]:
    """"*:2026-12-16:DMH:FOMC,NVDA:2027-02-24:AMC:财报" → {标的: [Event]}，* 为全部标的。"""
    out: dict[str, list[Event]] = {}
    for x in txt.split(","):
        p = [v.strip() for v in x.split(":")]
        if len(p) >= 2 and p[1]:
            tm = p[2].upper() if len(p) > 2 and p[2] else "DMH"
            if tm not in ("BMO", "DMH", "AMC"):
                raise ValueError(f"事件时间只能是 BMO / DMH / AMC：{x}")
            out.setdefault(p[0].upper(), []).append(Event(date.fromisoformat(p[1]), tm, p[3] if len(p) > 3 else ""))
    return out


def detect_event_variance_kink(slices: list[dict], now: datetime, events: list[Event] | None = None) -> list[dict]:
    """Detect upward IV kinks between neighboring calibrated expiries."""
    today = now.astimezone(ET).date()
    nodes = []
    for sl in slices:
        if sl.get("status", "ok") != "ok":
            continue
        try:
            expiry = date.fromisoformat(sl["expiry"])
            tau = float(sl["tau"])
            iv = float(sl["skew"]["atm_iv"])
        except (KeyError, TypeError, ValueError):
            continue
        if expiry >= today and math.isfinite(tau) and tau > 0 and 0.05 <= iv <= 1.80:
            nodes.append((tau, expiry, iv))
    if len(nodes) < 2:
        return []

    nodes.sort()
    med_iv = float(np.median([iv for _, _, iv in nodes]))
    calendar = sorted(((event.effective, event) for event in events or ()), key=lambda pair: pair[0])
    out = []
    for (t1, e1, iv1), (t2, e2, iv2) in zip(nodes, nodes[1:]):
        dte = (e2 - today).days
        if dte > 45 or e2 <= e1:
            continue
        iv_fwd = sf.forward_iv(iv1, t1, iv2, t2)
        if iv_fwd is None:
            continue
        jump, ratio = iv2 - iv1, iv_fwd / med_iv
        # Allow rounding at the inclusive thresholds when converting from vol points.
        if not (jump >= 0.08 - 1e-12 or (ratio >= 1.35 - 1e-12 and jump >= 0.035 - 1e-12)):
            continue
        matched = next((
            {"day": event.day.isoformat(), "timing": event.timing, "name": event.name,
             "effective": effective.isoformat()}
            for effective, event in calendar if e1 < effective <= e2
        ), None)
        out.append({"from": e1.isoformat(), "to": e2.isoformat(), "dte": dte, "iv_jump": jump,
                    "iv_fwd": iv_fwd, "fwd_ratio": ratio, "matched_event": matched,
                    "kind": "scheduled_kink" if matched else "unscheduled_kink"})
    return out


def sigma_event(term: float, base: float, dte: float, n: int = 1) -> float | None:
    if dte < n or n <= 0:
        return None
    variance = (term ** 2 * dte - base ** 2 * (dte - n)) / n
    return math.sqrt(variance) if math.isfinite(variance) and variance >= 0 else None


def event_move(sig: float) -> float:
    """σ_event → 预期事件跳空幅度（小数）：√(2/π)·σ/√252。"""
    return math.sqrt(2 / math.pi) * sig / math.sqrt(252)


def event_sigma_from_move(move: float) -> float:
    return move * math.sqrt(252) / math.sqrt(2 / math.pi)


def sigma_base(term: float, ev: float, dte: float, n: int = 1) -> float | None:
    """除事件清洁波动率（图 225 被裁，按同一方差恒等式反解）：√((σ²_term·DTE − σ²_event·N)/(DTE − N))。负方差 → None。"""
    if dte <= n:
        return None
    v = (term ** 2 * dte - ev ** 2 * n) / (dte - n)
    return math.sqrt(v) if v >= 0 else None


def event_block(slices: list[dict], ev: Event | None, now: datetime, hist_move: float | None = None) -> dict:
    """DTE 用有效业务日 252·τ_eff（日内连续，且与年化口径自洽）。σ_base 由不含事件的相邻期限给出：事件前最后一个到期日的 ATM IV，
    与事件后头两个到期日之间的 Forward IV；两者都有则取方差均值。hist_move 给定时改用历史跳空反推 σ_base。"""
    if ev is None:
        return {"status": "unavailable", "detail": "没有事件日程"}
    eff = ev.effective
    head = {"event": {"day": ev.day.isoformat(), "timing": ev.timing, "name": ev.name, "effective": eff.isoformat()}}
    n = now.astimezone(ET)
    if eff < n.date() or (eff == n.date() and (ev.timing != "DMH" or n.time() >= time(16, 0)) and n.time() >= OPEN_T):
        return {**head, "status": "unavailable", "detail": "事件已过"}
    pre = [s for s in slices if date.fromisoformat(s["expiry"]) < eff]
    post = [s for s in slices if date.fromisoformat(s["expiry"]) >= eff and s["tau"] * 252 >= 1]
    if not post:
        return {**head, "status": "unavailable", "detail": "没有覆盖事件的到期日"}
    v = lambda s: s["skew"]["atm_iv"] ** 2  # noqa: E731
    cands, src = [], []
    if pre:
        cands.append(v(pre[-1]))
        src.append(f"事件前 {pre[-1]['expiry']}")
    if len(post) >= 2:
        a, b = post[:2]
        f = sf.forward_iv(a["skew"]["atm_iv"], a["tau"], b["skew"]["atm_iv"], b["tau"])
        if f is not None and f > 0:
            cands.append(f ** 2)
            src.append(f"{post[0]['expiry']} → {post[1]['expiry']} 远期")
    d0 = post[0]["tau"] * 252
    t0 = post[0]["skew"]["atm_iv"]
    if hist_move is not None:
        se = event_sigma_from_move(hist_move)
        base, src = sigma_base(t0, se, d0), ["历史事件跳空反推"]
    elif cands:
        base = math.sqrt(sum(cands) / len(cands))
        se = sigma_event(t0, base, d0)
    else:
        return {**head, "status": "unavailable", "detail": "没有不含事件的相邻期限，无法分离基础波动率"}
    if se is None or base is None:
        return {**head, "status": "unavailable", "detail": "事件方差与基础方差不相容"}
    rows = [{"expiry": s["expiry"], "dte": s["tau"] * 252, "tau": s["tau"], "iv": s["skew"]["atm_iv"], "base_iv": sigma_base(s["skew"]["atm_iv"], se, s["tau"] * 252)}
            for s in post]
    return {**head, "status": "ok", "sigma_base": base, "sigma_event": se, "move_pct": event_move(se) * 100, "base_from": src, "by_expiry": rows}


# ---------------------------------------------------------------- 日线 RV
def ex_event_days(daily: list[dict], events: list[Event]) -> list[dict]:
    """Ex-Earnings：剔除事件生效日那一根日线，但保留它的收盘作次日前收（cone_ex 用 prev 字段）。"""
    bad = {e.effective.isoformat() for e in events}
    out, prev = [], None
    for d in daily:
        if d["day"] not in bad:
            out.append({**d, "prev": prev})
        prev = d["close"]
    return out


def yz_ex(daily: list[dict], events: list[Event], n: int) -> float | None:
    from app.engine.realized import yang_zhang
    rows = [d for d in ex_event_days(daily, events) if d["prev"] is not None][-n:]
    if len(rows) < n:
        return None
    o, h, l, c, p = (np.array([d[k] for d in rows], float) for k in ("open", "high", "low", "close", "prev"))
    return yang_zhang(o, h, l, c, p)
