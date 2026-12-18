"""GEX 计算（纯函数，无 I/O）。

09:15 期权尚未开盘，快照里的 Gamma 还是按前收盘价算的，因此用当日参考价 S 重算 Black-Scholes Gamma：
  T = max(到期前交易日数 / 252, 1/252)，r = 0.045，σ = 合约 IV。
单行权价 1% 美元 Gamma：CallGEX = +OI·Γ·100·S²·0.01，PutGEX = −OI·Γ·100·S²·0.01，NetGEX = 二者之和。

以下取舍是规格没有写明、由本实现补充的口径：
- 「显著」正峰：NetGEX > 0、不小于相邻行权价，且 ≥ 窗口内最大正 NetGEX 的 SIG_FRAC（20%）。
- FLIP：±8 步内，相邻行权价 NetGEX 由负转正（自下而上）的线性插值零点；有多个取离 S 最近的；精确到 0.1。
- RES / SUP：S 上方 / 下方、排除 CW 与 MAG 后最大的显著正峰。
- ATM IV：离 S 最近行权价的 Call、Put IV 均值（只用 IV > 0 的）。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from statistics import median

R = 0.045
SIG_FRAC = 0.20
_SQRT2PI = math.sqrt(2 * math.pi)


def bs_gamma(S: float, K: float, T: float, sigma: float, r: float = R) -> float:
    """Black-Scholes Gamma（无股息）。任何输入无效 → 0.0（不产生 NaN / 除零）。"""
    if not (S > 0 and K > 0 and T > 0 and sigma > 0) or not all(map(math.isfinite, (S, K, T, sigma))):
        return 0.0
    vt = sigma * math.sqrt(T)
    d1 = (math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / vt
    return math.exp(-0.5 * d1 * d1) / _SQRT2PI / (S * vt)


def bs_delta(S: float, K: float, T: float, sigma: float, is_call: bool, r: float = R) -> float | None:
    if not (S > 0 and K > 0 and T > 0 and sigma > 0):
        return None
    d1 = (math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / (sigma * math.sqrt(T))
    n = 0.5 * (1 + math.erf(d1 / math.sqrt(2)))
    return n if is_call else n - 1


def year_frac(trading_days: int) -> float:
    return max(trading_days / 252.0, 1 / 252.0)


@dataclass
class Contract:
    code: str
    strike: float
    is_call: bool
    oi: float
    iv: float              # 小数（0.25 = 25%）
    bid: float | None = None
    ask: float | None = None
    delta: float | None = None   # 快照（前收口径）
    expiry: str = ""


@dataclass
class Strike:
    k: float
    call_gex: float = 0.0
    put_gex: float = 0.0

    @property
    def net(self) -> float:
        return self.call_gex + self.put_gex


@dataclass
class Structure:
    spot: float
    step: float
    strikes: list[Strike]
    nodes: dict = field(default_factory=dict)       # CALL/PUT/FLIP/MAG/RES/SUP/ACC
    flags: dict = field(default_factory=dict)       # pw_inverted / no_reliable_flip / above_cw / mag_label
    regime: dict = field(default_factory=dict)      # pos_ratio / label
    vol: dict = field(default_factory=dict)         # atm_iv / move_pct / move_abs / tier
    walls: dict = field(default_factory=dict)       # near_cw / near_pw / in_zone_*
    window: tuple[float, float] = (0.0, 0.0)


def strike_step(strikes: list[float], spot: float) -> float:
    """S 上下各 6 个相邻行权价之差的中位数。"""
    ks = sorted(set(strikes))
    if len(ks) < 2:
        return max(spot * 0.01, 0.01)
    i = min(range(len(ks)), key=lambda j: abs(ks[j] - spot))
    near = ks[max(0, i - 6): i + 7]
    diffs = [b - a for a, b in zip(near, near[1:]) if b > a]
    return float(median(diffs)) if diffs else max(spot * 0.01, 0.01)


def gex_by_strike(contracts: list[Contract], spot: float, T: float, r: float = R) -> list[Strike]:
    by: dict[float, Strike] = {}
    mult = 100 * spot * spot * 0.01
    for c in contracts:
        g = bs_gamma(spot, c.strike, T, c.iv, r)
        v = (c.oi or 0.0) * g * mult
        s = by.setdefault(c.strike, Strike(c.strike))
        if c.is_call:
            s.call_gex += v
        else:
            s.put_gex -= v
    return [by[k] for k in sorted(by)]


def _peaks(rows: list[Strike]) -> list[Strike]:
    """显著正 NetGEX 局部峰（rows 按行权价升序）。"""
    pos = [s.net for s in rows if s.net > 0]
    if not pos:
        return []
    floor = max(pos) * SIG_FRAC
    out = []
    for i, s in enumerate(rows):
        left = rows[i - 1].net if i else -math.inf
        right = rows[i + 1].net if i + 1 < len(rows) else -math.inf
        if s.net > 0 and s.net >= floor and s.net >= left and s.net >= right:
            out.append(s)
    return out


def find_flip(rows: list[Strike], spot: float, step: float) -> float | None:
    near = [s for s in rows if abs(s.k - spot) <= 8 * step]
    eps = max((abs(s.net) for s in near), default=0.0) * 1e-6
    near = [s for s in near if abs(s.net) > eps]   # 净值≈0 的行权价（多空抵消）不打断穿越判断
    zeros = []
    for a, b in zip(near, near[1:]):
        if a.net < 0 < b.net:
            zeros.append(a.k + (b.k - a.k) * (-a.net) / (b.net - a.net))
    return round(min(zeros, key=lambda z: abs(z - spot)), 1) if zeros else None


def classify_regime(pos_ratio: float | None) -> str | None:
    if pos_ratio is None:
        return None
    return "POSITIVE" if pos_ratio >= 0.60 else "MIXED" if pos_ratio >= 0.40 else "NEGATIVE"


def vol_tier(iv: float | None, spot: float) -> dict:
    if not iv or iv <= 0:
        return {"atm_iv": None, "move_pct": None, "move_abs": None, "tier": None}
    mp = iv / math.sqrt(252)
    tier = "EXTREME" if mp >= 0.023 or iv >= 0.50 else "HIGH" if mp >= 0.014 else "MEDIUM" if mp >= 0.008 else "LOW"
    return {"atm_iv": iv, "move_pct": mp, "move_abs": spot * mp, "tier": tier}


def atm_iv(contracts: list[Contract], spot: float) -> float | None:
    ks = sorted({c.strike for c in contracts})
    if not ks:
        return None
    k = min(ks, key=lambda x: abs(x - spot))
    ivs = [c.iv for c in contracts if c.strike == k and c.iv and c.iv > 0]
    return sum(ivs) / len(ivs) if ivs else None


def analyze(contracts: list[Contract], spot: float, trading_days: int, r: float = R) -> Structure | None:
    if not contracts or not spot or spot <= 0:
        return None
    step = strike_step([c.strike for c in contracts], spot)
    rows = gex_by_strike(contracts, spot, year_frac(trading_days), r)
    half = max(0.10 * spot, 15 * step)
    win = [s for s in rows if abs(s.k - spot) <= half]
    st = Structure(spot=spot, step=step, strikes=rows, window=(spot - half, spot + half))
    if not win:
        return st
    # CW：NetGEX > 0 的最大峰（优先 K ≥ S）；PW：NetGEX < 0 的最深谷（严格排除 CW 行权价）→ 不会 CW == PW。
    # 不用单边 Call/Put GEX：0DTE 平值 Gamma 极大，两边都会落在平值行权价上。
    pos = [s for s in win if s.net > 0]
    up_pos = [s for s in pos if s.k >= spot]
    cw = max(up_pos or pos, key=lambda s: s.net) if pos else None
    neg = [s for s in win if s.net < 0 and (cw is None or s.k != cw.k)]
    pw = min(neg, key=lambda s: s.net) if neg else None
    flip = find_flip(win, spot, step)
    peaks = _peaks(win)
    near = [s for s in win if abs(s.k - spot) <= 6 * step]
    tot = sum(abs(s.net) for s in near)
    pos_ratio = sum(max(s.net, 0.0) for s in near) / tot if tot > 0 else None
    regime = classify_regime(pos_ratio)
    mag = min(peaks, key=lambda s: abs(s.k - spot)) if peaks else None
    others = [p for p in peaks if mag is None or p.k != mag.k]
    others = [p for p in others if cw is None or p.k != cw.k]
    res = max((p for p in others if p.k > spot), key=lambda s: s.net, default=None)
    sup = max((p for p in others if p.k < spot), key=lambda s: s.net, default=None)
    # ACC：排除 PW 所在行权价后最深的两档负 GEX（避免与 PW 同价叠线）
    acc = sorted((s for s in win if s.net < 0 and (pw is None or s.k != pw.k)), key=lambda s: s.net)[:2]
    st.nodes = {"CALL": cw.k if cw else None, "PUT": pw.k if pw else None, "FLIP": flip,
                "MAG": mag.k if mag else None, "RES": res.k if res else None, "SUP": sup.k if sup else None,
                "ACC": [s.k for s in acc]}
    pwk, cwk = st.nodes["PUT"], st.nodes["CALL"]
    st.flags = {"pw_inverted": pwk is not None and pwk > spot, "no_reliable_flip": flip is None,
                "above_cw": cwk is not None and spot > cwk,
                "mag_label": "NODE" if flip is None and regime == "NEGATIVE" else "MAG"}
    st.regime = {"pos_ratio": pos_ratio, "label": regime}
    st.vol = vol_tier(atm_iv(contracts, spot), spot)
    st.walls = {"near_cw": cwk is not None and abs(cwk - spot) <= step,
                "near_pw": pwk is not None and abs(spot - pwk) <= step,
                "in_zone_cw": cwk is not None and abs(cwk - spot) <= 0.35 * step,
                "in_zone_pw": pwk is not None and abs(spot - pwk) <= 0.35 * step}
    return st


def share_negative(rows: list[Strike], lo: float, hi: float) -> float | None:
    """[lo, hi] 内负 NetGEX 绝对值占全部绝对值的比例。"""
    sel = [s for s in rows if lo <= s.k <= hi]
    tot = sum(abs(s.net) for s in sel)
    return sum(-s.net for s in sel if s.net < 0) / tot if tot > 0 else None
