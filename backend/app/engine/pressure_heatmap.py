"""规格 1.3 时空二维对冲压力热力图。纯函数，无 I/O；在后台线程调用。

X = 09:30–16:00 ET 每分钟一个节点（0…390）；Y = 标的价格 S_g。t*_m = min(t_m, t_now)，M = 100，τ = max(T−t_m, 1/mins_per_year)。
  Z_Gamma         = Σ Q̂·M·Γ(S_g, K, σ(S_g), τ_m)·S_g²·0.01        continuous_chain：全链；discrete_strike：只取 K = S_g 的合约
  Z_DeltaPressure = Σ(−Q̂)·M·[Δ(S_g, σ(S_g), τ_m) − Δ(S_now, σ(S_now), τ_now)]·S_g
  Z_Charm         = Σ(−Q̂)·M·Charm(S_g, σ(S_g), τ_m)·Δt_10m·S_g    Δt_10m = 10/mins_per_year
  C = clip(Z / (0.5·max_S|Z| + 0.5·Z̄_max,20d + ε), −1, 1)         不满 20 日：Z̄ 用当期截面极值代替（分母 = max_S|Z|）
规格未给算法、由本项目定义（接口 definitions 同文标明）：
- 日内隐含标准差 = S_open·σ_ATM·√(1/252)；
- σ_i(S_g) = 合约自身 IV + eSSVI 在 ln(K/F) 随 S_g 平移后的增量；该到期日没有合格曲面时 σ_i 固定（规格 Python 同）；
- 等高线取 Γ 场沿价格轴的梯度（Speed 场）；Vanna 微标 = 该格 VEX 相对 10 分钟前的增减方向。
性能：当日到期合约逐分钟精算；其余到期日 τ ≥ 405 分钟、随时间极平滑，按 10 分钟节点精算后线性插值（有误差测试）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

import numpy as np
from scipy.special import ndtr

from app.engine.clock import YEAR_MIN
from app.engine.exposures import ZERO_DTE_BAND, M
from app.engine.greeks import SIGMA_FLOOR
from app.engine.surface import essvi_w

N_COLS = 391                  # 09:30 … 16:00
LENSES = ("gamma", "delta_pressure", "charm")
MODELS = ("naive", "orderflow")
SCOPES = ("all", "0dte")
STRIKE_MODES = ("discrete_strike", "continuous_chain")
# 累加场（第 0 轴）：delta_sum = M·ΣQ̂Δ（股），减去基准后才是 Delta Pressure
FIELDS = ("gamma", "gamma_discrete", "delta_sum", "charm", "speed", "vanna")
PEAKS = ("gamma", "gamma_discrete", "delta_pressure", "charm")   # 需要 20 日峰值的四种矩阵
NODE_STEP = 10
BASELINE_DAYS = 20
EPS = 1e-9
SIGMA_LO, SIGMA_HI = 0.05, 2.50
MAX_ELEMS = 600_000           # 单批 列×价格×合约 上限，控制内存与持锁时长
_C = 1.0 / np.sqrt(2.0 * np.pi)


def variant(model: str, scope: str) -> int:
    """Q̂ 矩阵的列号：naive/all, naive/0dte, orderflow/all, orderflow/0dte。"""
    return MODELS.index(model) * 2 + SCOPES.index(scope)


@dataclass
class Book:
    """某一时刻的归档状态快照：合约、IV、四种口径的 Q̂、曲面参数。"""
    idx: int                        # 第几分钟（09:30 = 0）
    spot: float
    strike: np.ndarray
    is_call: np.ndarray
    iv: np.ndarray
    rem: np.ndarray                 # 在节点 idx 时刻到结算的剩余交易分钟
    Q: np.ndarray                   # (n, 4)
    has_orderflow: bool = True
    rebuilt: bool = False           # 由逐笔成交重建
    surf: np.ndarray = field(default_factory=lambda: np.zeros((0, 8)))  # 每行：θ ρ ψ τ_p kmin kmax ln(F/S) –
    surf_i: np.ndarray | None = None  # 合约 → surf 行号，−1 = 该到期日无曲面

    mins_per_year: float = YEAR_MIN
    charm_dt_mins: float = 10.0

    def __len__(self):
        return len(self.strike)

    def take(self, m: np.ndarray) -> "Book":
        return Book(self.idx, self.spot, self.strike[m], self.is_call[m], self.iv[m], self.rem[m], self.Q[m],
                    self.has_orderflow, self.rebuilt, self.surf, None if self.surf_i is None else self.surf_i[m], self.mins_per_year, self.charm_dt_mins)


def make_book(idx: int, spot: float, chain, rem, q_naive, q_orderflow, day: date, *, surface: dict | None = None,
              rebuilt: bool = False, mins_per_year: float = YEAR_MIN, charm_dt_mins: float = 10.0) -> Book | None:
    """清洗后的链 + 两种 Q̂ → Book。Q̂ 全为 0 的合约不参与求和，直接去掉；没有有效合约返回 None。"""
    K, iv = np.asarray(chain.strike, dtype=float), np.asarray(chain.iv, dtype=float)
    n = len(K)
    if not n or not (np.isfinite(spot) and spot > 0):
        return None
    today = np.array([e == day for e in chain.expiry], dtype=bool) & (np.abs(K / spot - 1.0) <= ZERO_DTE_BAND)
    Q = np.zeros((n, 4))
    for j, q in ((0, q_naive), (2, q_orderflow)):
        if q is not None:
            Q[:, j] = np.nan_to_num(np.asarray(q, dtype=float), nan=0.0, posinf=0.0, neginf=0.0)
            Q[:, j + 1] = np.where(today, Q[:, j], 0.0)
    rows, at = [], {}
    for s in (surface or {}).get("slices") or []:
        p, pts = s.get("essvi"), s.get("points")
        if p and pts and s.get("F") and s.get("rmse_iv") is not None and s["rmse_iv"] <= 0.03:
            at[s["expiry"]] = len(rows)
            ks = [x["k"] for x in pts]
            rows.append([p["theta"], p["rho"], p["psi"], p["tau"], min(ks), max(ks), np.log(s["F"] / surface["spot"]), 0.0])
    si = np.array([at.get(e.isoformat(), -1) for e in chain.expiry], dtype=int)
    b = Book(idx, float(spot), K, np.asarray(chain.is_call, dtype=bool), iv, np.asarray(rem, dtype=float), Q,
             q_orderflow is not None, rebuilt, np.array(rows, dtype=float).reshape(-1, 8), si, mins_per_year, charm_dt_mins)
    ok = np.isfinite(K) & (K > 0) & np.isfinite(iv) & (iv > 0) & np.isfinite(b.rem) & (Q != 0).any(axis=1)
    return b.take(ok) if ok.any() else None


# ---------------- 网格 ----------------
def strike_step(strikes, spot: float) -> float | None:
    """最小活跃行权价间距：现价 ±5% 内相邻行权价差的众数。"""
    ks = np.unique(np.asarray(strikes, dtype=float))
    ks = ks[np.abs(ks / spot - 1.0) <= 0.05]
    d = np.round(np.diff(ks), 4)
    if not len(d):
        return None
    v, c = np.unique(d[d > 0], return_counts=True)
    return float(v[np.argmax(c)]) if len(v) else None


def price_grid(s_open: float, sigma_atm: float, step: float, n_sigma: float = 3.0) -> np.ndarray:
    """S_open ± nσ·日内隐含标准差，对齐 step 的整数倍（向外取整，保证覆盖）。"""
    if not all(np.isfinite(x) and x > 0 for x in (s_open, sigma_atm, step)):
        raise ValueError("开盘价 / σ_ATM / 步长必须为正的有限值")
    half = n_sigma * s_open * sigma_atm * np.sqrt(1.0 / 252.0)
    lo, hi = int(np.floor((s_open - half) / step + 1e-9)), int(np.ceil((s_open + half) / step - 1e-9))
    return np.arange(max(lo, 1), hi + 1) * step


# ---------------- 核 ----------------
def sigma_at_spot(b: Book, S) -> np.ndarray:
    """σ_i(S)：S 形状 (…, 1) → (…, n)；S = None 或无曲面 → 合约 IV。S = 快照现价时恒等于合约 IV。"""
    base = np.maximum(b.iv, SIGMA_FLOOR)
    S = np.asarray(S, dtype=float)
    if b.surf_i is None or not len(b.surf) or not (b.surf_i >= 0).any():
        return np.broadcast_to(base, np.broadcast_shapes(S.shape, base.shape))
    p = b.surf[np.maximum(b.surf_i, 0)]

    def smile(x):
        k = np.clip(np.log(b.strike / x) - p[:, 6], p[:, 4], p[:, 5])     # 不越出已校准的 k 区间
        return np.sqrt(np.maximum(essvi_w(k, p[:, 0], p[:, 1], p[:, 2]), 0.0) / p[:, 3])
    sig = base + smile(S) - smile(b.spot)
    sig = np.clip(sig, np.minimum(base, SIGMA_LO), np.maximum(base, SIGMA_HI))
    return np.where(b.surf_i >= 0, sig, base)


def _kernel(S, K, tau, sig, call, r, q) -> tuple:
    """Γ, Δ, Charm, Speed, Vanna；与 greeks.greeks 同式（测试对照），只少算 Theta。"""
    sq = np.sqrt(tau)
    ssq = sig * sq
    d1 = (np.log(S / K) + (r - q + 0.5 * sig * sig) * tau) / ssq
    d2 = d1 - ssq
    dq = np.exp(-q * tau)
    p = dq * _C * np.exp(-0.5 * d1 * d1)
    nd = dq * ndtr(d1)
    delta = np.where(call, nd, nd - dq)
    gamma = p / (S * ssq)
    charm = q * delta - p * (2.0 * (r - q) * tau - d2 * ssq) / (2.0 * tau * ssq)
    return gamma, delta, charm, -(gamma / S) * (d1 / ssq + 1.0), -p * d2 / sig


def fields(b: Book, grid: np.ndarray, dt_min, r: float, q: float) -> np.ndarray:
    """从快照时刻起经过 dt_min 分钟后的各场 → (len(FIELDS), 价格, 4, 列)。已结算的合约（剩余 ≤ 0）不计。"""
    dt = np.atleast_1d(np.asarray(dt_min, dtype=float))
    nc, ng, n = len(dt), len(grid), len(b)
    out = np.zeros((len(FIELDS), ng, 4, nc))
    if not n or not nc:
        return out
    sig = sigma_at_spot(b, grid[:, None])
    sg = grid[:, None]
    # K = S_g：行权价正好落在网格上的合约
    gi = np.clip(np.searchsorted(grid, b.strike), 0, ng - 1)
    gi = np.where((gi > 0) & (np.abs(grid[np.maximum(gi - 1, 0)] - b.strike) < np.abs(grid[gi] - b.strike)), gi - 1, gi)
    hit = np.flatnonzero(np.abs(grid[gi] - b.strike) < 1e-6)
    step = max(1, MAX_ELEMS // (ng * n))
    for a in range(0, nc, step):
        rem = b.rem[None, :] - dt[a:a + step, None]
        live = rem > 0
        tau = np.maximum(rem / b.mins_per_year, 1 / b.mins_per_year)
        g = _kernel(sg[None], b.strike, tau[:, None, :], sig[None], b.is_call, r, q)
        if live.all():
            Q = b.Q * M
            s = [np.moveaxis(x @ Q, (0, 1, 2), (2, 0, 1)) for x in g]
        else:
            s = [np.einsum("cgn,cn,nv->gvc", x, live, b.Q * M, optimize=True) for x in g]
        c = slice(a, a + rem.shape[0])
        S3 = grid[:, None, None]
        out[0, :, :, c] = s[0] * S3 ** 2 * 0.01
        out[2, :, :, c] = s[1]
        out[3, :, :, c] = -s[2] * (b.charm_dt_mins / b.mins_per_year) * S3
        out[4, :, :, c] = s[3] * S3 ** 3 * 1e-4
        out[5, :, :, c] = -s[4] * 0.01 * S3
        if len(hit):
            K = b.strike[hit]
            gam = _kernel(K, K, tau[:, hit], sig[gi[hit], hit], b.is_call[hit], r, q)[0] * live[:, hit] * K * K * 0.01 * M
            for j in range(gam.shape[0]):
                np.add.at(out[1, :, :, a + j], gi[hit], gam[j][:, None] * b.Q[hit])
    return out


def project(b: Book, grid: np.ndarray, last_idx: int, r: float, q: float, *, cancelled=None) -> np.ndarray | None:
    """前瞻区 (b.idx, last_idx]：固定 Q̂(t_now) 与曲面，逐分钟推演 → (F, 价格, 4, last_idx − b.idx)。"""
    dt = np.arange(1, last_idx - b.idx + 1, dtype=float)
    out = np.zeros((len(FIELDS), len(grid), 4, len(dt)))
    if not len(dt):
        return out
    near = b.rem <= dt[-1] + b.mins_per_year / 252 - 1e-9          # 当日到期：逐分钟精算
    for part, nodes in ((b.take(near), dt), (b.take(~near), np.unique(np.append(dt[::NODE_STEP], dt[-1])))):
        if not len(part):
            continue
        chunks = []
        for i in range(0, len(nodes), 20):
            if cancelled is not None and cancelled():
                return None
            chunks.append(fields(part, grid, nodes[i:i + 20], r, q))
        f = np.concatenate(chunks, axis=-1)
        if len(nodes) == len(dt):
            out += f
        else:
            j = np.clip(np.searchsorted(nodes, dt, side="right") - 1, 0, len(nodes) - 2)
            w = (dt - nodes[j]) / (nodes[j + 1] - nodes[j])
            out += f[..., j] * (1.0 - w) + f[..., j + 1] * w
    return out


def standing_delta(b: Book, s_now: float, elapsed_min: float, r: float, q: float) -> np.ndarray:
    """Delta Pressure 的基准：M·Σ Q̂(t*_m)·Δ(S_now, σ(S_now), τ_now) → (4,)。elapsed = t_now − 快照时刻。"""
    rem = b.rem - elapsed_min
    tau = np.maximum(rem / b.mins_per_year, 1 / b.mins_per_year)
    d = _kernel(s_now, b.strike, tau, sigma_at_spot(b, np.array([s_now])), b.is_call, r, q)[1]
    return (d * (rem > 0) * M) @ b.Q


def delta_pressure(delta_sum, base, grid) -> np.ndarray:
    """delta_sum (价格, 列)，base (列,) 或标量 → 美元。"""
    return -(delta_sum - base) * np.asarray(grid)[:, None]


def strike_bars(b: Book, grid, elapsed: float, r: float, q: float) -> tuple[np.ndarray, np.ndarray]:
    """左栏：t_now 时网格范围内各行权价的 GEX$(1%) / DEX$ / 10 分钟 CHEX$ → (行权价, (3, 行权价, 4))。"""
    rem = b.rem - elapsed
    m = (b.strike >= grid[0]) & (b.strike <= grid[-1]) & (rem > 0)
    x = b.take(m)
    ks, inv = np.unique(x.strike, return_inverse=True)
    v = np.zeros((3, len(ks), 4))
    if len(ks):
        g = _kernel(x.spot, x.strike, np.maximum(rem[m] / b.mins_per_year, 1 / b.mins_per_year), np.maximum(x.iv, SIGMA_FLOOR),
                    x.is_call, r, q)
        for i, p in enumerate((g[0] * x.spot ** 2 * 0.01, -g[1] * x.spot, -g[2] * (b.charm_dt_mins / b.mins_per_year) * x.spot)):
            np.add.at(v[i], inv, (p * M)[:, None] * x.Q)
    return ks, v


# ---------------- 归一化 / 覆盖层 ----------------
def column_peak(Z) -> np.ndarray:
    """max_S |Z(S, t_m)|；整列缺失 → NaN。"""
    a = np.abs(np.asarray(Z, dtype=float))
    ok = np.isfinite(a)
    return np.where(ok.any(axis=0), np.where(ok, a, 0.0).max(axis=0), np.nan)


def baseline_mean(days: list[np.ndarray], need: int = BASELINE_DAYS) -> np.ndarray | None:
    """过去 need 个交易日同一分钟峰值的均值（最后一轴 = 分钟）。不足 need 日返回 None；
    某分钟缺记录时在同日相邻 10 分钟内线性补，仍不足 need 日的分钟为 NaN。"""
    if len(days) < need:
        return None
    filled = []
    for d in days[-need:]:
        d = np.array(d, dtype=float)
        flat = d.reshape(-1, d.shape[-1])
        x = np.arange(d.shape[-1])
        for row in flat:
            have = np.flatnonzero(np.isfinite(row))
            if len(have) < 2:
                continue
            j = np.clip(np.searchsorted(have, x, side="right") - 1, 0, len(have) - 2)
            a, b = have[j], have[j + 1]
            inner = (x >= a) & (x <= b) & (b - a <= NODE_STEP) & ~np.isfinite(row)
            row[inner] = (row[a] + (row[b] - row[a]) * (x - a) / (b - a))[inner]
        filled.append(flat.reshape(d.shape))
    return np.mean(filled, axis=0)


def normalize(Z, zbar=None) -> tuple[np.ndarray, np.ndarray]:
    """→ (C_norm, 每列是否用到 20 日基准)。Z̄ 缺失（None / NaN）的列用当期截面极值代替。"""
    Z = np.asarray(Z, dtype=float)
    peak = column_peak(Z)
    zb = np.full(Z.shape[1], np.nan) if zbar is None else np.broadcast_to(np.asarray(zbar, dtype=float), (Z.shape[1],))
    used = np.isfinite(zb) & (zb >= 0)
    den = 0.5 * peak + 0.5 * np.where(used, zb, peak) + EPS
    return np.clip(Z / den, -1.0, 1.0), used


def vex_direction(V, lag: int = 1, min_share: float = 0.005) -> np.ndarray:
    """每格 VEX 相对 lag 列之前（服务固定取 10 分钟）的增减：+1 / −1；变化小于该列峰值 0.5% 或对照列缺失 → 0。"""
    V = np.asarray(V, dtype=float)
    out = np.zeros(V.shape, dtype=np.int8)
    if V.shape[1] <= lag:
        return out
    d = V[:, lag:] - V[:, :-lag]
    with np.errstate(invalid="ignore"):
        out[:, lag:] = np.where(np.abs(d) >= min_share * np.maximum(column_peak(V)[lag:], EPS), np.sign(np.nan_to_num(d)), 0)
    return out
