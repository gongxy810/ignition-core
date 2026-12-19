"""高阶 Greeks / 三因子做市商对冲流 / RND 诊断（任务说明 4.txt）。纯函数，safety = OBSERVATION_ONLY。

统一口径：5 分钟美元名义，正值 = 买入标的，负值 = 卖出标的。
持仓 Q̂：street_oi（Call +OI / Put −OI）；customer_long_0dte（客户净多 0DTE → 做市商双边均 −OI）。
rows 约定：[{"right":"C"|"P","strike","iv"(小数),"bid","ask","mid","oi","volume"}]
"""
from __future__ import annotations

import math

import numpy as np

from app.engine.greeks import SIGMA_FLOOR, greeks

SAFETY = "OBSERVATION_ONLY"
M = 100.0
TAU_MIN = 15.0 / (365 * 86400.0)       # 15 秒
SPOT_VOL_BETA = -0.8                   # [工程口径] 现货每 +1% 对应 ATM IV 约 −0.8 vol pt（经验值，换标的须重估）
VANNA_BUFFER_DAMP = 0.25
NATURAL_MIN_PER_YEAR = 365.0 * 1440.0  # 自然日历时钟（分钟/年）
FLIP_REL_TOL = 1e-9                    # Flip 支撑点：|GEX| 须 > 相对容差 × 曲线峰值
FLIP_ABS_TOL = 1e-6                    # 以及 > 绝对容差（USD），全零 / 下溢平台不构成翻转


def _finite_pos(x) -> bool:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return False
    return math.isfinite(v) and v > 0


def _row_quality(r) -> tuple:
    """同 (right, strike) 多条记录择优：非交叉 > 有有限正 MID > 价差更窄 > OI 更大。"""
    b, a, m = r.get("bid"), r.get("ask"), r.get("mid")
    crossed = b is not None and a is not None and float(b) > float(a)
    has_mid = m is not None and _finite_pos(m)
    spread = float(a) - float(b) if b is not None and a is not None and math.isfinite(float(a) - float(b)) else math.inf
    oi = float(r["oi"]) if r.get("oi") is not None and math.isfinite(float(r["oi"])) else -1.0
    return (not crossed, has_mid, -spread, oi)


def dedupe_rows(rows) -> list[dict]:
    """按 (right, strike) 去重归并，输出按 (right, strike) 严格递增。
    完全相同的重复快照只保留一条；内容不同的同键记录（如 SPX/SPXW 同日同价）报价/IV 取质量最优者，
    OI / volume 求和（两者均有限非负时；否则沿用最优者的原值交给下游有效性门拦截）。"""
    groups: dict[tuple, list[dict]] = {}
    for r in rows:
        try:
            k = float(r["strike"])
        except (TypeError, ValueError, KeyError):
            continue
        if not math.isfinite(k):
            continue
        key = (r.get("right"), k)
        g = groups.setdefault(key, [])
        if not any(x == r for x in g):              # 完全相同的重复快照
            g.append(r)
    out = []
    for key in sorted(groups, key=lambda x: (str(x[0]), x[1])):
        g = groups[key]
        best = dict(max(g, key=_row_quality))
        best["strike"] = key[1]
        if len(g) > 1:
            for fld in ("oi", "volume"):
                vals = [x.get(fld) for x in g]
                if all(v is not None and math.isfinite(float(v)) and float(v) >= 0 for v in vals):
                    best[fld] = float(sum(float(v) for v in vals))
            best["merged"] = len(g)
        out.append(best)
    return out


def bsm_greeks(spot, strike, sigma, tau, is_call, r=0.0, q=0.0) -> dict:
    """解析 1/2/3 阶 BSM。charm_per_year = ∂Δ/∂t（年）；vanna = ∂Δ/∂σ；speed = ∂Γ/∂S；zomma = ∂Γ/∂σ。
    公开入口：spot / strike / sigma / tau 须有限（非有限 → ValueError）；有效值的 σ、τ 仍按下界做数值保护。"""
    for name, v in (("spot", spot), ("strike", strike), ("sigma", sigma), ("tau", tau)):
        if not np.all(np.isfinite(np.asarray(v, float))):
            raise ValueError(f"bsm_greeks: {name} 含 NaN/Inf")
    if not (np.all(np.asarray(spot, float) > 0) and np.all(np.asarray(strike, float) > 0)):
        raise ValueError("bsm_greeks: spot / strike 必须 > 0")
    sig = np.maximum(np.asarray(sigma, float), SIGMA_FLOOR)
    tau = np.maximum(np.asarray(tau, float), TAU_MIN)
    g = greeks(spot, strike, tau, sig, is_call, r, q)
    from app.engine.greeks import bsm_price
    vega = float(spot) * np.exp(-q * tau) * np.exp(-0.5 * g["d1"] ** 2) / np.sqrt(2 * np.pi) * np.sqrt(tau)
    return {"price": bsm_price(spot, strike, tau, sig, is_call, r, q), "delta": g["delta"], "gamma": g["gamma"],
            "vega": vega, "vanna": g["vanna"], "charm_per_year": g["charm"], "speed": g["speed"], "zomma": g["zomma"]}


def _arr(rows, key):
    return np.array([np.nan if r.get(key) is None else float(r[key]) for r in rows], dtype=float)


def _scalar_ok(spot, tau) -> bool:
    try:
        s, t = float(spot), float(tau)
    except (TypeError, ValueError):
        return False
    return math.isfinite(s) and s > 0 and math.isfinite(t) and t >= TAU_MIN


def _valid(rows, spot, tau):
    """有效合约门（4.txt §2.1）：IV、OI、K 有限；IV > σ 下限；OI ≥ 0（合法 0 保留为零暴露，负值/NaN/Inf 拒绝）；
    spot、tau 有限且达门槛。"""
    iv, oi = _arr(rows, "iv"), _arr(rows, "oi")
    K = _arr(rows, "strike")
    if not _scalar_ok(spot, tau):
        return np.zeros(len(rows), dtype=bool)
    return np.isfinite(iv) & (iv > SIGMA_FLOOR) & np.isfinite(oi) & (oi >= 0) & np.isfinite(K) & (K > 0)


def _select(rows, spot, tau):
    rows = dedupe_rows(rows)
    ok = _valid(rows, spot, tau)
    return [r_ for r_, k in zip(rows, ok) if k]


def rows_from_chain(chain, exp) -> list[dict]:
    """Chain（engine.exposures.Chain）→ 单到期日 rows，按 (right, strike) 去重归并。"""
    rows = []
    for i in range(len(chain)):
        if chain.expiry[i] != exp:
            continue
        b, a_ = float(chain.bid[i]), float(chain.ask[i])
        rows.append({"right": "C" if chain.is_call[i] else "P", "strike": float(chain.strike[i]), "iv": float(chain.iv[i]),
                     "bid": b, "ask": a_, "mid": (a_ + b) / 2 if np.isfinite(a_ + b) else None, "oi": float(chain.oi[i]),
                     "volume": float(chain.volume[i])})
    return dedupe_rows(rows)


def strike_gex_profile(rows, spot, tau, r=0.0, q=0.0, convention: str = "street_oi") -> list[dict]:
    """同一切片、同一持仓约定的单执行价 GEX（USD/1%）。"""
    sel = _select(rows, spot, tau)
    if not sel:
        return []
    K, iv = _arr(sel, "strike"), _arr(sel, "iv")
    call = np.array([x["right"] == "C" for x in sel])
    g = bsm_greeks(spot, K, iv, tau, call, r, q)["gamma"]
    usd = _book(sel, convention) * M * g * spot * spot * 0.01
    by_k: dict[float, float] = {}
    for k, v in zip(K, usd):
        by_k[float(k)] = by_k.get(float(k), 0.0) + float(v)
    return [{"strike": k, "gex": by_k[k]} for k in sorted(by_k)]


def slice_levels(rows, spot, tau, r=0.0, q=0.0, convention: str = "street_oi", span: float = 0.08, steps: int = 81) -> dict:
    """单到期日 PW / ZG / CW：墙来自同切片单执行价 GEX（上墙须正 GEX）；zero_gamma 为同切片全链重估的可靠 Flip。"""
    prof = strike_gex_profile(rows, spot, tau, r, q, convention)
    if not prof:
        return {"status": "unavailable", "put_wall": None, "call_wall": None, "zero_gamma": None, "convention": convention}
    sep = separate_walls(prof, spot)
    sel = _select(rows, spot, tau)
    grid = np.linspace(spot * (1 - span), spot * (1 + span), steps)
    zg = _first_flip(grid, _gex_curve(sel, grid, tau, 0.0, r, q, convention), spot)
    return {"status": "ok", "put_wall": sep["put_wall"], "call_wall": sep["call_wall"], "zero_gamma": zg,
            "zero_gamma_method": "dynamic_flip_same_slice", "convention": convention, "strike_profile": prof}


def _book(rows, convention: str):
    call = np.array([r["right"] == "C" for r in rows])
    oi = np.nan_to_num(_arr(rows, "oi"))
    if convention == "street_oi":
        return np.where(call, 1.0, -1.0) * oi
    if convention == "customer_long_0dte":
        return -oi
    raise ValueError(convention)


def three_factor_demand(rows, spot: float, tau: float, *, delta_spot_pct_5m: float, delta_iv_pts_5m: float,
                        r: float = 0.0, q: float = 0.0, clock_minutes_per_year: float = NATURAL_MIN_PER_YEAR) -> dict:
    """Gamma / Vanna / Charm 5 分钟美元名义对冲需求，两套持仓口径并列。
    Vanna 必须 × spot（防 SPX 上约 7000 倍的单位错配）。
    clock_minutes_per_year：tau 所用时钟的「每年分钟数」。charm_per_year = ∂Δ/∂t 以该时钟的年为单位，
    5 分钟增量 = charm_per_year × 5 / clock_minutes_per_year（自然时钟 = /365 × 5/1440；
    SPX 业务时钟 102060 时不得再 /365，否则低估 525600/102060 ≈ 5.15 倍）。"""
    try:
        cm = float(clock_minutes_per_year)
        shocks_ok = math.isfinite(float(delta_spot_pct_5m)) and math.isfinite(float(delta_iv_pts_5m))
    except (TypeError, ValueError):
        cm, shocks_ok = float("nan"), False
    if not (math.isfinite(cm) and cm > 0) or not shocks_ok:
        return {"status": "unavailable", "safety": SAFETY, "detail": "时钟或 5 分钟变动参数非有限"}
    sel = _select(rows, spot, tau)
    if not sel:
        return {"status": "unavailable", "safety": SAFETY}
    K, iv = _arr(sel, "strike"), _arr(sel, "iv")
    call = np.array([r["right"] == "C" for r in sel])
    g = bsm_greeks(spot, K, iv, tau, call, r, q)
    out = {"status": "ok", "safety": SAFETY, "unit": "USD_5m (+买入标的 / −卖出标的)", "conventions": {},
           "clock_minutes_per_year": cm, "clock_basis": "natural" if cm == NATURAL_MIN_PER_YEAR else "business"}
    for conv in ("street_oi", "customer_long_0dte"):
        Q = _book(sel, conv)
        net_gex_1pct = float((Q * M * g["gamma"]).sum() * spot ** 2 * 0.01)
        vanna_sh = float((Q * M * g["vanna"]).sum() * 0.01)                    # 账面股数 / 1 vol pt（做市商期权账面 Δ 变化）
        charm_sh_day = float((Q * M * g["charm_per_year"]).sum() * 1440.0 / cm)  # 账面股数 / 1440 时钟分钟（自然时钟 = 日历日）
        gamma_d = -net_gex_1pct * delta_spot_pct_5m
        vanna_d = -vanna_sh * spot * delta_iv_pts_5m
        charm_d = -(charm_sh_day * spot * 5.0 / 1440.0)
        out["conventions"][conv] = {"net_gex_1pct": net_gex_1pct, "vanna_shares_per_vol_pt": vanna_sh,
                                    "charm_shares_per_day": charm_sh_day, "gamma_demand_usd": gamma_d,
                                    "vanna_demand_usd": vanna_d, "charm_demand_usd": charm_d,
                                    "total_3factor_demand_usd": gamma_d + vanna_d + charm_d}
    return out


def detect_mid_butterfly_violations(rows, tol_abs: float = 0.05, tol_rel: float = 0.02) -> dict:
    """同权行权价序列的 MID 蝶式凸性检查（非等距用加权插值）：mid[i] > 邻点插值 + tol → 违规（交叉价/陈旧离群）。
    交叉报价（bid > ask）直接标违规。"""
    bad: list[dict] = []
    total = 0
    rows = dedupe_rows(rows)                         # (right, strike) 去重：保证差分节点严格递增，杜绝 k2 == k0 除零
    for right in ("C", "P"):
        pts = sorted(((float(r["strike"]), r) for r in rows if r["right"] == right and r.get("mid") is not None
                      and float(r["mid"]) > 0), key=lambda x: x[0])
        # 交叉价
        for k, r in pts:
            if r.get("bid") is not None and r.get("ask") is not None and r["bid"] > r["ask"]:
                bad.append({"right": right, "strike": k, "reason": "crossed_quote"})
        pts = [(k, r) for k, r in pts if not (r.get("bid") is not None and r.get("ask") is not None and r["bid"] > r["ask"])]
        total += len(pts)
        for _ in range(3):                          # 迭代剔除最严重离群，避免一个坏点连累邻居
            worst, w_i = 0.0, None
            for i in range(1, len(pts) - 1):
                (k0, a), (k1, b), (k2, c) = pts[i - 1], pts[i], pts[i + 1]
                if not (k0 < k1 < k2):
                    continue
                w = (k1 - k0) / (k2 - k0)
                interp = (1 - w) * float(a["mid"]) + w * float(c["mid"])
                excess = float(b["mid"]) - interp
                if excess > max(tol_abs, tol_rel * float(b["mid"])) and excess > worst:
                    worst, w_i = excess, i
            if w_i is None:
                break
            bad.append({"right": right, "strike": pts[w_i][0], "reason": "butterfly_convexity", "excess": worst})
            pts.pop(w_i)
    return {"violations": bad, "n_violations": len(bad), "n_cleaned_points": total - sum(1 for b in bad if b["reason"] != "crossed_quote"),
            "strikes": sorted({b["strike"] for b in bad})}


def _interp_delta_iv(pts, target):
    pts = sorted(pts)
    for (d0, v0), (d1, v1) in zip(pts, pts[1:]):
        if d0 <= target <= d1 and d1 > d0:
            return v0 + (v1 - v0) * (target - d0) / (d1 - d0)
    return None


def _rr25_at(spot, K, iv, call, tau, r, q):
    d = bsm_greeks(spot, K, iv, tau, call, r, q)["delta"]
    c = [(abs(x), v) for x, v, c_ in zip(d, iv, call) if c_]
    p = [(abs(x), v) for x, v, c_ in zip(d, iv, call) if not c_]
    c25, p25 = _interp_delta_iv(c, 0.25), _interp_delta_iv(p, 0.25)
    return c25, p25


def smile_diagnostics(rows, spot: float, tau: float, *, r=0.0, q=0.0, bf25_hist: list[float] | None = None,
                      observed_drr25_pts: float | None = None, spot_move_pct: float = 0.0) -> dict:
    """25Δ 蝶式 + Sticky-Strike skew_gamma（现货 ±1% 扰动、固定各行权价 IV 重算 RR25）。"""
    sel = _select(rows, spot, tau)
    if len(sel) < 6:
        return {"status": "unavailable", "safety": SAFETY}
    K, iv = _arr(sel, "strike"), _arr(sel, "iv")
    call = np.array([r_["right"] == "C" for r_ in sel])
    d0 = bsm_greeks(spot, K, iv, tau, call, r, q)["delta"]
    near = np.argsort(np.abs(np.abs(d0) - 0.5))[:4]
    atm = float(np.median(iv[near]))
    c25, p25 = _rr25_at(spot, K, iv, call, tau, r, q)
    if c25 is None or p25 is None:
        return {"status": "unavailable", "safety": SAFETY, "detail": "25Δ 无法插值"}
    bf25 = (0.5 * (c25 + p25) - atm) * 100
    out = {"status": "ok", "safety": SAFETY, "atm_iv": atm, "iv_25c": c25, "iv_25p": p25, "rr25_pts": (c25 - p25) * 100, "bf25": bf25}
    if bf25_hist and len(bf25_hist) >= 5 and np.std(bf25_hist) > 1e-9:
        out["bf25_z"] = float((bf25 - np.mean(bf25_hist)) / np.std(bf25_hist))
    rr = {}
    for tag, s in (("up", spot * 1.01), ("dn", spot * 0.99)):
        a, b = _rr25_at(s, K, iv, call, tau, r, q)           # 固定各 strike IV，只动现货
        rr[tag] = None if a is None or b is None else (a - b) * 100
    if rr["up"] is None or rr["dn"] is None:
        out["skew_gamma_vol_pts"] = None
        return out
    rr0 = out["rr25_pts"]
    slope = (rr["up"] - rr["dn"]) / 2.0                       # vol pt / 1%
    sg = float(np.clip(rr["up"] + rr["dn"] - 2 * rr0, -12.0, 12.0))
    out.update({"skew_slope_pts_per_pct": slope, "skew_gamma_vol_pts": sg})
    if observed_drr25_pts is not None:
        passive = slope * spot_move_pct + 0.5 * sg * spot_move_pct ** 2
        out.update({"passive_spot_slide": passive, "excess_rr25_shift": observed_drr25_pts - passive})
    return out


# ---------------- RND + 墙体防坍缩 ----------------
def walls_collapsed(spot: float, put_wall, call_wall) -> bool:
    if not all(_finite_pos(x) for x in (spot, put_wall, call_wall)):
        return True
    spot, put_wall, call_wall = map(float, (spot, put_wall, call_wall))
    return put_wall > spot * 1.002 or call_wall < spot * 0.998 or call_wall - put_wall < spot * 0.001


def separate_walls(strike_profile, spot: float) -> dict:
    """从单执行价 strike_profile [{"strike","gex"}] 重新分离：call_wall = spot 上方最大正 GEX；put_wall = spot 下方最负 GEX
    （无负值则取绝对值最大）；zero_gamma = 累计 GEX 过零点（线性插值，取离 spot 最近）。"""
    pts = sorted((float(p["strike"]), float(p["gex"])) for p in strike_profile if p.get("gex") is not None)
    if not pts:
        return {"put_wall": None, "call_wall": None, "zero_gamma": None}
    above = [(k, g) for k, g in pts if k >= spot]
    below = [(k, g) for k, g in pts if k <= spot]
    pos_above = [x for x in above if x[1] > 0]
    cw = max(pos_above, key=lambda x: x[1])[0] if pos_above else None   # 上墙必须为正 GEX；全负 → 缺失（交由降级）
    if below:
        neg = [x for x in below if x[1] < 0]
        pw = min(neg, key=lambda x: x[1])[0] if neg else max(below, key=lambda x: abs(x[1]))[0]
    else:
        pw = None
    cum, zs = 0.0, []
    prev = None
    for k, g in pts:
        cum += g
        if prev is not None and (prev[1] < 0) != (cum < 0) and cum != prev[1]:
            zs.append(prev[0] + (k - prev[0]) * (0 - prev[1]) / (cum - prev[1]))
        prev = (k, cum)
    zg = min(zs, key=lambda z: abs(z - spot)) if zs else None
    return {"put_wall": pw, "call_wall": cw, "zero_gamma": zg, "zero_gamma_method": "cumulative_strike_gex"}


def em_rails_1sd(spot: float, atm_iv, tau: float):
    """模块 4.2 ±1SD EM 轨道（S·σ·√τ，图 403）；缺 IV / τ 返回 None。"""
    try:
        iv, t = float(atm_iv), float(tau)
    except (TypeError, ValueError):
        return None
    if not (iv > 0 and t > 0 and spot > 0) or not math.isfinite(iv * t):
        return None
    em = spot * iv * math.sqrt(t)
    return (spot - em, spot + em)


def resolve_walls(spot: float, put_wall=None, call_wall=None, strike_profile=None, em_rails=None) -> dict:
    """RND 拆墙统一口径（/api/vol/rnd 与 /api/hgreeks 共用）：
    已给上下墙有效 → 'given'；坍缩 → 用 strike_profile 重拆 → 'strike_profile'；仍无法分离 → 4.2 ±1SD EM 轨道 → 'em_1sd'；
    都没有 → source=None（前端显示 —）。"""
    zero_gamma = None
    if not walls_collapsed(spot, put_wall, call_wall):
        return {"put_wall": put_wall, "call_wall": call_wall, "zero_gamma": None, "source": "given", "wall_guard_triggered": False}
    if strike_profile:
        sep = separate_walls(strike_profile, spot)
        zero_gamma = sep["zero_gamma"]
        if not walls_collapsed(spot, sep["put_wall"], sep["call_wall"]):
            return {"put_wall": sep["put_wall"], "call_wall": sep["call_wall"], "zero_gamma": zero_gamma,
                    "source": "strike_profile", "wall_guard_triggered": True}
    if em_rails is not None and em_rails[0] < spot < em_rails[1]:
        return {"put_wall": float(em_rails[0]), "call_wall": float(em_rails[1]), "zero_gamma": zero_gamma,
                "source": "em_1sd", "wall_guard_triggered": True}
    return {"put_wall": None, "call_wall": None, "zero_gamma": zero_gamma, "source": None, "wall_guard_triggered": True}


def wall_probabilities(ks, cdf, walls: dict) -> dict:
    """P(S_T < put_wall)、P(S_T > call_wall)，在 RND CDF 上插值；墙缺失 → None。"""
    ks = np.asarray(ks, float)
    cdf = np.asarray(cdf, float)

    def at(x):
        return None if x is None or not len(ks) or not (ks[0] <= x <= ks[-1]) else float(np.interp(x, ks, cdf))

    pb, pa = at(walls.get("put_wall")), at(walls.get("call_wall"))
    return {"p_below_pw": pb, "p_above_cw": None if pa is None else 1.0 - pa}


def local_rnd(rows, spot: float, tau: float, *, put_wall=None, call_wall=None, strike_profile=None, r: float = 0.0,
              em_rails=None) -> dict:
    """局部 Breeden-Litzenberger：清洗后 OTM 价格（put 经 parity 转 call 价）→ 二阶差分 → 截负归一。
    准入与归一化前后均核验有限性（strike/mid/spot/tau/r、质量、PDF、CDF 单调、分位数），失败 → unavailable。"""
    try:
        r = float(r)
    except (TypeError, ValueError):
        r = float("nan")
    if not _scalar_ok(spot, tau) or not math.isfinite(r):
        return {"status": "unavailable", "safety": SAFETY, "detail": "spot / tau / r 非有限或不达门槛"}
    rows = dedupe_rows(rows)
    clean = detect_mid_butterfly_violations(rows)
    bad = {(b["right"], b["strike"]) for b in clean["violations"]}
    mids = {}
    for r_ in rows:
        if not _finite_pos(r_.get("mid")) or not _finite_pos(r_.get("strike")) or (r_["right"], float(r_["strike"])) in bad:
            continue
        mids.setdefault(float(r_["strike"]), {})[r_["right"]] = float(r_["mid"])
    disc = math.exp(-r * tau)
    fs = [k + (d["C"] - d["P"]) / disc for k, d in mids.items()
          if "C" in d and "P" in d and abs(k - spot) <= 0.03 * spot]
    if len(fs) < 2:
        return {"status": "unavailable", "safety": SAFETY, "mid_butterfly": clean}
    F = float(np.median(fs))
    ks, cs = [], []
    for k in sorted(mids):
        d = mids[k]
        if k >= F and "C" in d:
            ks.append(k); cs.append(d["C"])
        elif k < F and "P" in d:
            ks.append(k); cs.append(d["P"] + (F - k) * disc)         # parity：C = P + (F−K)·disc
    if len(ks) < 7:
        return {"status": "unavailable", "safety": SAFETY, "mid_butterfly": clean, "detail": "清洗后点数不足"}
    k, c = np.array(ks), np.array(cs)
    pdf = np.zeros_like(k)
    for i in range(1, len(k) - 1):
        h1, h2 = k[i] - k[i - 1], k[i + 1] - k[i]
        pdf[i] = 2.0 * ((c[i + 1] - c[i]) / h2 - (c[i] - c[i - 1]) / h1) / (h1 + h2) / disc
    if not (np.all(np.isfinite(k)) and np.all(np.isfinite(c)) and np.all(np.diff(k) > 0)):
        return {"status": "unavailable", "safety": SAFETY, "mid_butterfly": clean, "detail": "价格/行权价非有限或不严格递增"}
    pdf = np.maximum(pdf, 0.0)
    integ = getattr(np, "trapezoid", None) or np.trapz
    mass = float(integ(pdf, k))
    if not np.all(np.isfinite(pdf)) or not math.isfinite(mass) or mass <= 1e-12:
        return {"status": "unavailable", "safety": SAFETY, "mid_butterfly": clean, "detail": "密度非有限或质量为零"}
    pdf /= mass
    cdf = np.concatenate([[0.0], np.cumsum(0.5 * (pdf[1:] + pdf[:-1]) * np.diff(k))])
    if not (np.all(np.isfinite(cdf)) and cdf[-1] > 0):
        return {"status": "unavailable", "safety": SAFETY, "mid_butterfly": clean, "detail": "CDF 非有限"}
    cdf = np.clip(cdf / cdf[-1], 0, 1)
    if not (np.all(np.isfinite(pdf)) and np.all(np.diff(cdf) >= -1e-12)):
        return {"status": "unavailable", "safety": SAFETY, "mid_butterfly": clean, "detail": "PDF/CDF 校验失败"}
    q_ = lambda p: float(np.interp(p, cdf, k))  # noqa: E731
    qs = {p: q_(p) for p in (0.10, 0.25, 0.75, 0.90)}
    if not all(math.isfinite(v) for v in qs.values()):
        return {"status": "unavailable", "safety": SAFETY, "mid_butterfly": clean, "detail": "分位数非有限"}
    rw = resolve_walls(spot, put_wall, call_wall, strike_profile, em_rails)
    guard, walls, zero_gamma = rw["wall_guard_triggered"], {"put_wall": rw["put_wall"], "call_wall": rw["call_wall"]}, rw["zero_gamma"]
    return {"status": "ok", "safety": SAFETY, "F": F, "p10": q_(0.10), "p25": q_(0.25), "mode": float(k[int(np.argmax(pdf))]),
            "p75": q_(0.75), "p90": q_(0.90), **wall_probabilities(k, cdf, walls),
            "walls": walls, "walls_source": rw["source"], "wall_guard_triggered": bool(guard), "zero_gamma": zero_gamma, "mid_butterfly": clean,
            "grid": {"strike": k.tolist(), "pdf": pdf.tolist(), "cdf": cdf.tolist()}}


# ---------------- 三阶结构 ----------------
def speed_cliff_strike(rows, spot: float, tau: float, *, r=0.0, q=0.0, convention: str = "street_oi") -> dict:
    """spot ± max(25, 10%·spot) 内 |Speed USD/pt| 最大的行权价（Σ Q̂·M·Speed·S²，按行权价合并）。"""
    sel = _select(rows, spot, tau)
    if not sel:
        return {"status": "unavailable", "safety": SAFETY}
    K, iv = _arr(sel, "strike"), _arr(sel, "iv")
    call = np.array([r_["right"] == "C" for r_ in sel])
    sp = bsm_greeks(spot, K, iv, tau, call, r, q)["speed"]
    usd = _book(sel, convention) * M * sp * spot ** 2
    band = max(25.0, 0.10 * spot)
    by_k: dict[float, float] = {}
    for k, v in zip(K, usd):
        if abs(k - spot) <= band:
            by_k[float(k)] = by_k.get(float(k), 0.0) + float(v)
    if not by_k:
        return {"status": "unavailable", "safety": SAFETY}
    k_star = max(by_k, key=lambda x: abs(by_k[x]))
    return {"status": "ok", "safety": SAFETY, "speed_cliff_strike": k_star, "speed_usd_per_pt": by_k[k_star], "convention": convention}


def _gex_curve(rows_sel, spot_grid, tau, iv_shift, r, q, convention):
    K, iv = _arr(rows_sel, "strike"), _arr(rows_sel, "iv") + iv_shift
    call = np.array([r_["right"] == "C" for r_ in rows_sel])
    Q = _book(rows_sel, convention)
    out = []
    for s in spot_grid:
        g = bsm_greeks(s, K, iv, tau, call, r, q)["gamma"]
        out.append(float((Q * M * g).sum() * s * s * 0.01))
    return np.array(out)


def _first_flip(grid, curve, center):
    """可靠 0-Gamma 穿越：只在相邻「支撑点」之间找异号（支撑点 = 有限且 |GEX| 超过数值容差）；
    全零 / 下溢平台被跳过，不构成翻转。无可靠穿越 → None。"""
    grid, curve = np.asarray(grid, float), np.asarray(curve, float)
    fin = np.isfinite(curve) & np.isfinite(grid)
    if not fin.any():
        return None
    tol = max(FLIP_ABS_TOL, FLIP_REL_TOL * float(np.max(np.abs(curve[fin]))))
    sup = [i for i in range(len(grid)) if fin[i] and abs(curve[i]) > tol]
    flips = []
    for i, j in zip(sup, sup[1:]):
        a, b = curve[i], curve[j]
        if (a < 0) != (b < 0):
            flips.append(float(grid[i] + (grid[j] - grid[i]) * (0 - a) / (b - a)))
    return min(flips, key=lambda f: abs(f - center)) if flips else None


def zomma_flip_shift(rows, spot: float, tau: float, *, r=0.0, q=0.0, convention: str = "street_oi",
                     span: float = 0.08, steps: int = 36) -> dict:
    """全链 IV 平移 0 / +1 vol pt，各在 36 步网格上线性插值求最靠近中心的 0-Gamma，输出 f1 − f0。"""
    sel = _select(rows, spot, tau)
    if not sel:
        return {"status": "unavailable", "safety": SAFETY}
    grid = np.linspace(spot * (1 - span), spot * (1 + span), steps)
    f0 = _first_flip(grid, _gex_curve(sel, grid, tau, 0.0, r, q, convention), spot)
    f1 = _first_flip(grid, _gex_curve(sel, grid, tau, 0.01, r, q, convention), spot)
    return {"status": "ok" if f0 is not None and f1 is not None else "unavailable", "safety": SAFETY, "zero_gamma_f0": f0,
            "zero_gamma_f1": f1, "zomma_flip_shift_per_vol_pt": None if f0 is None or f1 is None else f1 - f0}


# ---------------- 情景推演 ----------------
def build_future_scenarios(rows, spot: float, tau: float, *, r=0.0, q=0.0, convention: str = "street_oi",
                           rnd: dict | None = None, walls: dict | None = None, em_cone: dict | None = None,
                           moves=(-0.02, -0.01, 0.01, 0.02)) -> dict:
    sel = _select(rows, spot, tau)
    if not sel:
        return {"status": "unavailable", "safety": SAFETY, "scenarios": []}
    grid = np.linspace(spot * 0.95, spot * 1.05, 101)
    gex = _gex_curve(sel, grid, tau, 0.0, r, q, convention)
    zg = _first_flip(grid, gex, spot)                  # 当前（未冲击）可靠 Flip
    gtol = max(FLIP_ABS_TOL, FLIP_REL_TOL * float(np.max(np.abs(gex))))
    K, iv = _arr(sel, "strike"), _arr(sel, "iv")
    call = np.array([r_["right"] == "C" for r_ in sel])
    Q = _book(sel, convention)
    g0 = bsm_greeks(spot, K, iv, tau, call, r, q)
    vanna_book = float((Q * M * g0["vanna"]).sum() * 0.01)
    scen = []
    for mv in moves:
        tgt = spot * (1 + mv)
        path = np.linspace(spot, tgt, 41)
        gp = np.interp(path, grid, gex)
        dlnS_pct = np.diff(np.log(path)) * 100.0
        gamma_hedge = float(-(0.5 * (gp[1:] + gp[:-1]) * dlnS_pct).sum())
        d_iv = SPOT_VOL_BETA * mv * 100.0
        vanna_hedge = -vanna_book * spot * d_iv
        zg_shock = _first_flip(grid, _gex_curve(sel, grid, tau, d_iv / 100.0, r, q, convention), spot)  # 按本档冲击后 IV 重算
        crossed_zg = zg is not None and (min(spot, tgt) <= zg <= max(spot, tgt))
        end_neg = float(np.interp(tgt, grid, gex)) < -gtol      # 可靠负 Gamma（超过数值容差）
        supported = gp[np.abs(gp) > gtol]
        entered_negative = bool(np.any((supported[:-1] > 0) & (supported[1:] < 0)))
        vanna_damped = False
        if mv < 0 and end_neg and entered_negative and vanna_hedge > 0:
            vanna_hedge *= VANNA_BUFFER_DAMP            # 只削弱正向 Vanna 缓冲（≤25%）；负向 Vanna 卖压绝不削减
            vanna_damped = True
        total = gamma_hedge + vanna_hedge
        if mv < 0 and end_neg:
            note = ("跌破零Gamma进入负Gamma加速，严禁盲目左侧接刀" if entered_negative
                    else "负Gamma区下跌，追跌对冲放大波动，谨慎")
        elif mv > 0 and end_neg:
            note = "负Gamma区上行，追涨对冲放大波动，谨慎"
        elif crossed_zg:
            note = "穿越零Gamma，对冲方向切换"
        else:
            note = "正Gamma区，做市商对冲倾向压制波动"
        w = walls or {}
        scen.append({"move_pct": mv * 100, "target_spot": tgt, "iv_shock_pts": d_iv, "gamma_hedge_usd": gamma_hedge,
                     "vanna_hedge_usd": vanna_hedge, "est_dealer_hedge_demand_usd": total,
                     "dealer_hedge_dir": "buy" if total > 1e6 else "sell" if total < -1e6 else "neutral",
                     "projected_zero_gamma": zg_shock, "current_zero_gamma": zg, "vanna_damped": vanna_damped,
                     "negative_gamma_at_target": end_neg,
                     "wall_breached": bool((w.get("put_wall") is not None and tgt < w["put_wall"])
                                           or (w.get("call_wall") is not None and tgt > w["call_wall"])),
                     "rnd_tail_prob": None if not rnd or rnd.get("status") != "ok" else
                     float(np.interp(tgt, rnd["grid"]["strike"], rnd["grid"]["cdf"])) if mv < 0 else
                     float(1 - np.interp(tgt, rnd["grid"]["strike"], rnd["grid"]["cdf"])),
                     "note": note})
    return {"status": "ok", "safety": SAFETY, "zero_gamma": zg, "em_cone": em_cone, "scenarios": scen,
            "convention": convention}
