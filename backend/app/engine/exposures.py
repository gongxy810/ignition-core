"""模块 1 敞口与关键点位：docs/specs/module1-implementation.md A/C/D/E 节；module1-formulas.md §3、§4、§6（D2/D4/D9/D10/D11）。

所有函数为纯函数（numpy），在后台线程调用；输入是一条已清洗的期权链 Chain。
五种敞口的唯一算子是 compute_chain_exposures（规格 1.1 §3.B），其余函数都调用它。
Q̂ 口径（A 节）：naive（+OI Call / −OI Put）、volume（同号，用当日成交量）；
orderflow 动态校准与 0DTE 基数的 Q̂ 由 engine/positions.py 给出；vendor 口径只有夜航社按行权价的净值，不在此处。
M = 100。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime

import numpy as np
from scipy.optimize import brentq

from app.engine.clock import YEAR_MIN, pm_close_remaining, tau_years
from app.engine.greeks import greeks
from app.timeutil import ET

M = 100.0
GRID_N = 121                 # §4 图 82/216
GRID_LO, GRID_HI = 0.85, 1.15  # §4 图 224
XTOL = 1e-4                  # §4 图 222
LN_MONEYNESS_MAX = 0.35      # D 节 2
ZERO_DTE_BAND = 0.05         # D 节 2：0DTE 视图 ±5%
KAPPA_DEFAULT = 1.2          # E 节 VT：满 20 日回归前用常数
VT_DISCRETE_THRESHOLD = -1e6  # D4：GEX(K) < −$1M

TAU_FLOOR = 1.0 / YEAR_MIN   # §2：τ_eff = max(τ, 1/mins_per_year)
METRICS = ("dex_shares", "dex_usd", "gex_shares_1pct", "gex_usd_1pct", "gex_shares_1pt", "gex_usd_1pt",
           "vex_shares", "vex_usd", "chex_15m_shares", "chex_15m_usd", "chex_1d_shares", "chex_1d_usd", "spex_usd")


def compute_chain_exposures(S, strikes, tau, r, q, iv, is_call, q_dealer, mult: float = M, *, bid=None,
                            ln_max: float | None = LN_MONEYNESS_MAX, book_view: bool = False, mins_per_year: float = YEAR_MIN, charm_dt_mins: float = 15.0) -> dict:
    """规格 1.1 §3.B 向量化算子（逐合约，未聚合）。q_dealer = 做市商带符号净持仓 Q̂（>0 净多期权，<0 净空）。

    τ_eff = max(τ, 1/mins_per_year)；σ = max(IV, 1e-4)；Greeks 含连续分红 / 融券收益率 q（engine/greeks.py）。
    DEX_sh = −Q̂·M·Δ（book_view 去负号）     GEX_sh,1% = Q̂·M·Γ·0.01S    GEX_sh,1pt = Q̂·M·Γ
    VEX_sh = −Q̂·M·Vanna·0.01               CHEX_sh = −Q̂·M·Charm·Δt（默认 15m = 15/mins_per_year，1d = 1/252）
    以上 × S = 美元；SPEX$ = Q̂·M·Speed·S³·(0.01)²
    过滤：Bid==0（传入 bid 时）、|ln(K/S)| > ln_max、IV 缺失 / ≤0、Q̂ 非有限值 → 该合约各项为 0，`valid`=False。
    返回 {METRICS 各项, "valid", "greeks"}。
    """
    S = float(S)
    if not (np.isfinite(S) and S > 0):
        raise ValueError(f"现价无效: {S}")
    if not np.isfinite(mins_per_year) or mins_per_year <= 0 or not np.isfinite(charm_dt_mins) or charm_dt_mins <= 0:
        raise ValueError('交易分钟与 Charm 时间步必须为正数')
    K, t, sig, Q = np.broadcast_arrays(*(np.asarray(x, dtype=float) for x in (strikes, tau, iv, q_dealer)))
    call = np.broadcast_to(np.asarray(is_call, dtype=bool), K.shape)
    valid = np.isfinite(K) & (K > 0) & np.isfinite(sig) & (sig > 0) & np.isfinite(Q) & np.isfinite(t)
    if ln_max is not None:
        valid &= np.abs(np.log(np.where(K > 0, K, S) / S)) <= ln_max
    if bid is not None:
        valid &= np.nan_to_num(np.asarray(bid, dtype=float), nan=0.0) > 0
    # 无效合约先换成安全占位（平值、σ=1），避免除零 / log 警告；输出再清零
    g = greeks(S, np.where(valid, K, S), np.maximum(np.where(np.isfinite(t), t, 1.0), 1.0 / mins_per_year),
               np.where(valid, sig, 1.0), call, r, q)
    qm = np.where(valid, Q, 0.0) * mult
    gamma, vex, charm = qm * g["gamma"], -qm * g["vanna"] * 0.01, -qm * g["charm"]
    out = {"dex_shares": (qm if book_view else -qm) * g["delta"], "gex_shares_1pct": gamma * 0.01 * S,
           "gex_shares_1pt": gamma, "vex_shares": vex, "chex_15m_shares": charm * (charm_dt_mins / mins_per_year),
           "chex_1d_shares": charm / 252, "spex_usd": qm * g["speed"] * S ** 3 * 1e-4}
    for usd, sh in (("dex_usd", "dex_shares"), ("gex_usd_1pct", "gex_shares_1pct"), ("gex_usd_1pt", "gex_shares_1pt"),
                    ("vex_usd", "vex_shares"), ("chex_15m_usd", "chex_15m_shares"), ("chex_1d_usd", "chex_1d_shares")):
        out[usd] = out[sh] * S
    return {**out, "valid": valid, "greeks": g}


@dataclass
class Chain:
    """一条期权链（多到期日）。数组等长；iv 为小数。"""
    strike: np.ndarray
    is_call: np.ndarray
    expiry: list[date]
    iv: np.ndarray
    oi: np.ndarray
    volume: np.ndarray
    bid: np.ndarray
    ask: np.ndarray
    delta_vendor: np.ndarray | None = None  # 链快照自带 delta（仅用于交叉核对 / HIRO 优先取值）
    meta: dict = field(default_factory=dict)
    bid_sz: np.ndarray | None = None  # 挂单量（MooMoo 快照 bid_vol/ask_vol；规格 3.2 LiquidityScore 用）
    ask_sz: np.ndarray | None = None

    def __len__(self):
        return len(self.strike)

    def take(self, mask: np.ndarray) -> "Chain":
        idx = np.flatnonzero(mask)
        return Chain(self.strike[idx], self.is_call[idx], [self.expiry[i] for i in idx], self.iv[idx], self.oi[idx],
                     self.volume[idx], self.bid[idx], self.ask[idx],
                     None if self.delta_vendor is None else self.delta_vendor[idx], dict(self.meta),
                     None if self.bid_sz is None else self.bid_sz[idx], None if self.ask_sz is None else self.ask_sz[idx])


def preprocess(chain: Chain, S: float, *, zero_dte_only: bool = False, today: date | None = None) -> tuple[Chain, dict]:
    """D 节：剔除 bid==0、|ln(K/S)|>0.35（0DTE ±5%）、IV 缺失/≤0（不算 Greeks、不进敞口）。三类分别计数。"""
    n = len(chain)
    bid0 = ~(chain.bid > 0)
    lnm = np.abs(np.log(chain.strike / S))
    far = lnm > LN_MONEYNESS_MAX
    if zero_dte_only:
        today = today or datetime.now(ET).date()  # 美东日期：宿主机时区（如 UTC 云主机）不影响 0DTE 判定
        is0 = np.array([e == today for e in chain.expiry], dtype=bool)
        far = far | (np.abs(chain.strike / S - 1.0) > ZERO_DTE_BAND)
    else:
        is0 = np.ones(n, dtype=bool)
    no_iv = ~(np.nan_to_num(chain.iv, nan=0.0) > 0) | ~np.isfinite(chain.iv)
    oi = np.asarray(chain.oi, dtype=float)
    vol = np.asarray(chain.volume, dtype=float)
    # OI 必须有限且 ≥ 0（合法 0 保留为零暴露）；volume 允许缺失（NaN），但 ±Inf / 负值拒绝
    bad_oi = ~np.isfinite(oi) | (np.nan_to_num(oi, nan=-1.0) < 0) | np.isinf(vol) | (np.nan_to_num(vol, nan=0.0) < 0)
    keep = is0 & ~bid0 & ~far & ~no_iv & ~bad_oi
    stats = {"input": n, "dropped_bid0": int((is0 & bid0).sum()), "dropped_moneyness": int((is0 & ~bid0 & far).sum()),
             "dropped_no_iv": int((is0 & ~bid0 & ~far & no_iv).sum()),
             "dropped_bad_oi": int((is0 & ~bid0 & ~far & ~no_iv & bad_oi).sum()), "kept": int(keep.sum())}
    return chain.take(keep), stats


def q_hat(chain: Chain, mode: str) -> np.ndarray:
    """A 节：naive = ±OI；volume = ±当日成交量（Call +，Put −）。"""
    sign = np.where(chain.is_call, 1.0, -1.0)
    if mode == "naive":
        return sign * chain.oi
    if mode == "volume":
        return sign * chain.volume
    raise ValueError(f"本函数不处理口径 {mode}")


def taus(chain: Chain, now: datetime, mins_per_year: float = YEAR_MIN, *, pm_0dte: bool = False) -> np.ndarray:
    cache: dict[date, float] = {}
    return np.array([cache[e] if e in cache else cache.setdefault(e, tau_years(e, now, mins_per_year, pm_0dte=pm_0dte)) for e in chain.expiry])


def _strike_sum(K: np.ndarray, v: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    ks, inv = np.unique(K, return_inverse=True)
    return ks, np.bincount(inv, weights=v, minlength=len(ks))


def exposures(chain: Chain, S: float, Q: np.ndarray, tau: np.ndarray, *, r: float = 0.0, q: float = 0.0,
              chex_dt: str = "15m", book_view: bool = False, mins_per_year: float = YEAR_MIN, charm_dt_mins: float = 15.0) -> dict:
    """C 节五种敞口：逐合约 → 按行权价 Σ → 全链 Σ。返回逐行权价数组与合计。

    DEX_sh = Σ(−Q̂)MΔ（book_view 去负号）；DEX$ = DEX_sh·S
    GEX_sh,1% = ΣQ̂MΓ(0.01S)；GEX$,1% = ΣQ̂MΓS²·0.01；GEX_sh,1pt = ΣQ̂MΓ；GEX$,1pt = ΣQ̂MΓS
    VEX_sh = Σ(−Q̂)M·Vanna·0.01；VEX$ = VEX_sh·S
    CHEX_sh = Σ(−Q̂)M·Charm·Δt；CHEX$ = CHEX_sh·S
    SPEX$ = ΣQ̂M·Speed·S³·(0.01)²
    """
    # 输入已由 preprocess 清洗，这里不再按虚值距离过滤（ln_max=None）
    c = compute_chain_exposures(S, chain.strike, tau, r, q, chain.iv, chain.is_call, Q, ln_max=None, book_view=book_view,
                                mins_per_year=mins_per_year, charm_dt_mins=charm_dt_mins)
    g = c["greeks"]
    per = {k: c[k] for k in METRICS if not k.startswith("chex")}
    per["chex_shares"], per["chex_usd"] = c[f"chex_{chex_dt}_shares"], c[f"chex_{chex_dt}_usd"]
    out: dict = {"by_strike": {}, "total": {}}
    ks = None
    for k, v in per.items():
        ks, s = _strike_sum(chain.strike, v)
        out["by_strike"][k] = s
        out["total"][k] = float(v.sum())
    out["strikes"] = ks if ks is not None else np.array([])
    # Call / Put 分项（墙体用）
    for side, m in (("call", chain.is_call), ("put", ~chain.is_call)):
        ks_all = out["strikes"]
        vals = np.zeros(len(ks_all))
        if m.any():
            kk, ss = _strike_sum(chain.strike[m], per["gex_usd_1pct"][m])
            vals[np.searchsorted(ks_all, kk)] = ss
        out["by_strike"][f"gex_usd_1pct_{side}"] = vals
    out["greeks"] = g
    out["params"] = {"r": r, "q": q, "chex_dt": chex_dt, "book_view": book_view, "M": M}
    return out


# ---------------- 关键点位（E 节）----------------
def g_agg(Sx: float, chain: Chain, Q: np.ndarray, tau: np.ndarray, r: float, q: float) -> float:
    """§4 图 235：G_agg(S*) = Σ Q̂ M Γ(S*, K, σ, τ) S*²·0.01（σ 按行权价固定，原文 Python 同）。"""
    g = greeks(Sx, chain.strike, tau, chain.iv, chain.is_call, r, q)["gamma"]
    return float(np.sum(Q * M * g) * Sx * Sx * 0.01)


def g_eff(Sx: float, S: float, chain: Chain, Q: np.ndarray, tau: np.ndarray, r: float, q: float, kappa: float) -> float:
    """§4 图 271/255：G_eff(S*) = ΣQ̂MS*[Γ(S*,σ*)(0.01S*) + Vanna(S*,σ*)(−0.01κ)]，σ* = clip(σ − κ ln(S*/S), 0.05, 2.5)。"""
    sig = np.clip(chain.iv - kappa * np.log(Sx / S), 0.05, 2.5)
    g = greeks(Sx, chain.strike, tau, sig, chain.is_call, r, q)
    return float(np.sum(Q * M * Sx * (g["gamma"] * 0.01 * Sx + g["vanna"] * (-0.01 * kappa))))


def find_root(fn, S: float, vals: np.ndarray | None = None) -> dict:
    """E 节寻根：[0.85S, 1.15S] 121 点网格 → 所有变号区间 brentq(xtol=1e-4)；
    多根时取离现价最近且 dG/dS*>0 的根（D2：按「局限」条款）。无正斜率根时返回 None 并给出原因。
    vals：网格上已算好的函数值（向量化时传入）。连续多点恰为 0（Gamma 下溢）不是穿越，不算根。"""
    grid = np.linspace(GRID_LO * S, GRID_HI * S, GRID_N)
    vals = np.array([fn(x) for x in grid]) if vals is None else np.asarray(vals, dtype=float)
    if not np.isfinite(vals).all():
        return {"value": None, "status": "numeric_error", "roots": []}
    roots = []
    for i in range(GRID_N - 1):
        a, b = vals[i], vals[i + 1]
        if a == 0.0:
            if i and vals[i - 1] * b < 0:
                roots.append((grid[i], 1.0 if b > 0 else -1.0))
        elif a * b < 0:
            x = brentq(fn, grid[i], grid[i + 1], xtol=XTOL)
            roots.append((x, 1.0 if b > a else -1.0))
    pos = [x for x, slope in roots if slope > 0]
    if not roots:
        return {"value": None, "status": "no_root", "roots": []}
    if not pos:
        return {"value": None, "status": "no_positive_slope_root", "roots": [float(x) for x, _ in roots]}
    best = min(pos, key=lambda x: abs(x - S))
    return {"value": float(best), "status": "ok", "roots": [float(x) for x, _ in roots]}


def zero_gamma(chain, S, Q, tau, r=0.0, q=0.0) -> dict:
    return find_root(lambda x: g_agg(x, chain, Q, tau, r, q), S)


def vol_trigger(chain, S, Q, tau, r=0.0, q=0.0, kappa=KAPPA_DEFAULT) -> dict:
    res = find_root(lambda x: g_eff(x, S, chain, Q, tau, r, q, kappa), S)
    res["kappa"] = kappa
    res["kappa_source"] = "constant_1.2（未满 20 日回归）"
    return res


def vflip(strikes: np.ndarray, gex_usd_1pct: np.ndarray) -> float | None:
    """§4 图 219：K_VFlip = argmin_K Σ_{Kj≤K} GEX$,1%(Kj)。"""
    if len(strikes) == 0:
        return None
    return float(strikes[int(np.argmin(np.cumsum(gex_usd_1pct)))])


def vt_discrete(strikes, gex_usd_1pct, S) -> float | None:
    """§4 图 240 + D4：argmin_{K<S, GEX(K)<−$1M} GEX$,1%(K)。"""
    m = (strikes < S) & (gex_usd_1pct < VT_DISCRETE_THRESHOLD)
    if not m.any():
        return None
    idx = np.flatnonzero(m)
    return float(strikes[idx[np.argmin(gex_usd_1pct[idx])]])


def walls(strikes, gex_call, gex_put) -> dict:
    """§4 图 238/242/246 + D11：CW = argmax GEX_Call；PW = argmin GEX_Put；Abs = argmax |Call|+|Put|。
    D11：无正（负）值时返回 None（界面显示「无」）。"""
    out = {"call_wall": None, "put_wall": None, "abs_gamma": None}
    if len(strikes) == 0:
        return out
    if (gex_call > 0).any():
        out["call_wall"] = float(strikes[int(np.argmax(gex_call))])
    if (gex_put < 0).any():
        out["put_wall"] = float(strikes[int(np.argmin(gex_put))])
    out["abs_gamma"] = float(strikes[int(np.argmax(np.abs(gex_call) + np.abs(gex_put)))])
    return out


def em_1d(chain: Chain, S: float, today: date) -> dict:
    """D9：EM₁d 用 ATM 跨式（最近到期日 ≥ today，离 S 最近的行权价，Call 中间价 + Put 中间价）。"""
    exps = sorted({e for e in chain.expiry if e >= today})
    for e in exps:
        m = np.array([x == e for x in chain.expiry])
        ks = np.unique(chain.strike[m])
        if not len(ks):
            continue
        k = ks[np.argmin(np.abs(ks - S))]
        c = m & (chain.strike == k) & chain.is_call
        p = m & (chain.strike == k) & ~chain.is_call
        if c.any() and p.any():
            mid = lambda i: (chain.bid[i] + chain.ask[i]) / 2.0  # noqa: E731
            ci, pi = np.flatnonzero(c)[0], np.flatnonzero(p)[0]
            if chain.bid[ci] > 0 and chain.bid[pi] > 0:
                return {"value": float(mid(ci) + mid(pi)), "expiry": e.isoformat(), "strike": float(k), "status": "ok"}
    return {"value": None, "status": "unavailable"}


def gex_levels(strikes, gex_usd_1pct, dex_usd, S, em: float | None) -> dict:
    """§4 图 167/153 + D9：[S−EM, S+EM] 内各自除以区间最大绝对值，按 |GEX̃|+|DEX̃| 降序取前 10，编号 1–10。"""
    if em is None or len(strikes) == 0:
        return {"levels": [], "status": "unavailable" if em is None else "empty"}
    m = (strikes >= S - em) & (strikes <= S + em)
    if not m.any():
        return {"levels": [], "status": "empty"}
    k, g, d = strikes[m], gex_usd_1pct[m], dex_usd[m]
    gn = g / (np.max(np.abs(g)) or 1.0)
    dn = d / (np.max(np.abs(d)) or 1.0)
    score = np.abs(gn) + np.abs(dn)
    order = np.argsort(-score, kind="stable")[:10]
    return {"levels": [{"rank": i + 1, "strike": float(k[j]), "score": float(score[j])} for i, j in enumerate(order)],
            "status": "ok"}


def max_pain(chain: Chain, expiry: date) -> float | None:
    """§4 图 169：单到期日 argmin_P Σ_K [OI_C max(0,P−K) + OI_P max(0,K−P)]·M。"""
    m = np.array([e == expiry for e in chain.expiry])
    if not m.any():
        return None
    K, oi, call = chain.strike[m], chain.oi[m], chain.is_call[m]
    cands = np.unique(K)
    pain = [np.sum(np.where(call, oi * np.maximum(0, P - K), oi * np.maximum(0, K - P))) * M for P in cands]
    return float(cands[int(np.argmin(pain))])


def zero_dte_mask(chain: Chain, now: datetime) -> np.ndarray:
    """§4 图 162：τ ≤ 24h（日历小时）。"""
    from app.engine.clock import SETTLE_T
    out = []
    for e in chain.expiry:
        settle = datetime.combine(e, SETTLE_T, ET)
        out.append(0 <= (settle - now).total_seconds() <= 24 * 3600)
    return np.array(out, dtype=bool)


def compute_levels(chain: Chain, S: float, now: datetime, *, mode: str = "naive", r: float = 0.0, q: float = 0.0,
                   kappa: float = KAPPA_DEFAULT, mins_per_year: float = YEAR_MIN, pm_0dte: bool = False) -> dict:
    """一次算齐 E 节全部点位 + C 节合计（服务层在后台线程调用）。"""
    if pm_0dte and pm_close_remaining(now) <= 0:
        today = now.astimezone(ET).date()
        chain = chain.take(np.array([e > today for e in chain.expiry], dtype=bool))
    clean, stats = preprocess(chain, S)
    if len(clean) == 0:
        return {"status": "insufficient_sample", "preprocess": stats}
    Q = q_hat(clean, mode)
    tau = taus(clean, now, mins_per_year, pm_0dte=pm_0dte)
    ex = exposures(clean, S, Q, tau, r=r, q=q, mins_per_year=mins_per_year)
    ks, bs = ex["strikes"], ex["by_strike"]
    w = walls(ks, bs["gex_usd_1pct_call"], bs["gex_usd_1pct_put"])
    m0 = zero_dte_mask(clean, now)
    w0 = {"call_wall": None, "put_wall": None, "status": "no_0dte"}
    if m0.any():
        c0 = clean.take(m0)
        ex0 = exposures(c0, S, q_hat(c0, mode), tau[m0], r=r, q=q, mins_per_year=mins_per_year)
        ww = walls(ex0["strikes"], ex0["by_strike"]["gex_usd_1pct_call"], ex0["by_strike"]["gex_usd_1pct_put"])
        w0 = {"call_wall": ww["call_wall"], "put_wall": ww["put_wall"], "status": "ok"}
    today = now.date()
    em = em_1d(clean, S, today)
    exp0 = min((e for e in clean.expiry if e >= today), default=None)
    return {
        "status": "ok", "spot": S, "mode": mode, "params": {"r": r, "q": q, "M": M},
        "preprocess": stats,
        "zero_gamma": zero_gamma(clean, S, Q, tau, r, q),
        "vol_trigger": vol_trigger(clean, S, Q, tau, r, q, kappa),
        "vt_discrete": vt_discrete(ks, bs["gex_usd_1pct"], S),
        "vflip": vflip(ks, bs["gex_usd_1pct"]),
        **w, "zero_dte_walls": w0,
        "em_1d": em,
        "gex_levels": gex_levels(ks, bs["gex_usd_1pct"], bs["dex_usd"], S, em.get("value")),
        "max_pain": {"expiry": exp0.isoformat() if exp0 else None, "value": max_pain(clean, exp0) if exp0 else None},
        "totals": ex["total"],
        "by_strike": {"strike": ks.tolist(), **{k: v.tolist() for k, v in bs.items()}},
    }
