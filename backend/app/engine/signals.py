"""信号 5.1–5.4：docs/specs/module3-5-surface-signals.md §5（逐行移植原文四个检测函数，缺输入一律降级）。

每个检测器返回 {"status": ok|unavailable|insufficient_sample, "signal": dict|None, "missing": [...]}。
min_of_day：自 09:30 起的分钟序号 0–389。
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

COOLDOWN_MIN = 30          # 5.1：同方向触发后 30 分钟冷却
PIVOT_LEFT, PIVOT_RIGHT = 10, 2
NEAR_WALL = 0.0020         # 5.1 第 5 节：前方正 Gamma 节点 < 0.20%


def _missing(state: dict, keys) -> list[str]:
    return [k for k in keys if state.get(k) is None or
            (isinstance(state[k], float) and not np.isfinite(state[k]))]


def _res(status: str, signal=None, missing=None, **extra) -> dict:
    return {"status": status, "signal": signal, "missing": missing or [], **extra}


def _zstat(*zs: dict) -> str | None:
    """任一 Z 不可用 → 返回对应状态。"""
    for z in zs:
        if not z or z.get("status") not in ("ok", "insufficient_sample"):
            return "unavailable"
        if z["status"] == "ok" and (z.get("z") is None or not np.isfinite(z["z"])):
            return "unavailable"
    for z in zs:
        if z.get("status") == "insufficient_sample":
            return "insufficient_sample"
    return None


# ---------------- 5.1 ----------------
def _degraded(degraded: list[str], **extra) -> dict:
    """温和降级：核心输入在、辅助字段缺 → status=ok，但标注 degraded（不触发信号），不卡死在「无数据」。"""
    detail = ("降级运行：缺 " + "、".join(degraded)) if degraded else None
    return _res("ok", degraded=degraded, **({"detail": detail} if detail else {}), **extra)


def detect_0dte_gamma_squeeze(state: dict, z_hiro: dict, z_liq_c: dict, z_liq_p: dict, min_of_day: int,
                              cancel_z_min: float = 2.0, hiro_z_min: float = 2.50) -> dict:
    if min_of_day < 10 or min_of_day >= 380:
        return _res("suspended", detail="开盘前 10 分钟 / 收盘前 10 分钟挂起")
    s = state
    # 硬性输入：现价 + 方向基准（VWAP，SPX 无量时由时间加权均价顶替）+ 对应方向噪音带
    if miss := _missing(s, ["spot", "vwap"]):
        return _res("unavailable", missing=miss)
    if s["spot"] <= 0:
        return _res("unavailable", missing=["spot"])
    up = s["spot"] >= s["vwap"]
    if miss := _missing(s, ["upper_noise"] if up else ["lower_noise"]):
        return _res("unavailable", missing=miss)
    negative = False
    soft = ["tide_5m_diff"]
    speed = ["call_wall_0dte", "local_spex", "spex_p85"]
    if up:
        negative = s.get("local_gex") is not None and s["local_gex"] < 0
        if not negative:
            soft += speed
    else:
        soft += ["vol_trigger", "total_net_gex"]
    degraded = _missing(s, soft)
    book = z_liq_c if up else z_liq_p
    book_name = "z_liq_otm_call" if up else "z_liq_otm_put"
    if zs := _zstat(z_hiro):
        return _res(zs, missing=["z_hiro_0dte_5m"])
    zbs = _zstat(book)
    if zbs == "insufficient_sample":
        return _res(zbs, missing=[book_name])
    if zbs:  # 订单簿撤单 Z 暂缺：降级，不影响其它子项显示
        degraded.append(book_name)
    if degraded:
        return _degraded(degraded)
    zh, zb = z_hiro["z"], book["z"]
    up_struct = up and (negative or (s["spot"] > s["call_wall_0dte"] and s["local_spex"] < -s["spex_p85"]))
    if up_struct and s["spot"] > s["upper_noise"] and s["spot"] > s["vwap"] and zh >= hiro_z_min and s["tide_5m_diff"] > 0 and zb >= cancel_z_min:
        return _res("ok", {"signal": "BULLISH_0DTE_GAMMA_SQUEEZE", "direction": "up", "entry_ref": s["spot"],
                           "trailing_stop": max(s["upper_noise"], s["vwap"]), "z_hiro_0dte": round(zh, 2),
                           "z_book_withdrawal": round(zb, 2)})
    dn_struct = not up and (s["spot"] < s["vol_trigger"]) and (s["total_net_gex"] < 0.0)
    if dn_struct and s["spot"] < min(s["lower_noise"], s["vwap"]) and zh <= -hiro_z_min and s["tide_5m_diff"] < 0 and zb >= cancel_z_min:
        return _res("ok", {"signal": "BEARISH_GAMMA_AIR_POCKET", "direction": "down", "entry_ref": s["spot"],
                           "trailing_stop": min(s["lower_noise"], s["vwap"]), "z_hiro_0dte": round(zh, 2),
                           "z_book_withdrawal": round(zb, 2)})
    return _res("ok")


def near_positive_gamma_wall(spot: float, direction: str, strikes, gex) -> dict | None:
    """5.1 第 5 节：运行方向前方最近的正 GEX 大节点（[工程口径]：GEX$,1% > 0 中前 5 大）。"""
    k = np.asarray(strikes, dtype=float)
    g = np.asarray(gex, dtype=float)
    pos = np.flatnonzero(g > 0)
    if not len(pos) or len(k) != len(g) or spot is None or spot <= 0:
        return None
    big = pos[np.argsort(-g[pos])[:5]]
    ahead = [i for i in big if (k[i] > spot if direction == "up" else k[i] < spot)]
    if not ahead:
        return None
    i = min(ahead, key=lambda j: abs(k[j] - spot))
    dist = abs(k[i] - spot) / spot
    return {"strike": float(k[i]), "distance_pct": dist * 100, "warn": round(dist, 12) < NEAR_WALL,
            "warning": "临近前方正 Gamma 减速墙" if round(dist, 12) < NEAR_WALL else None}


# ---------------- 5.2 ----------------
@dataclass
class Pivot:
    min_idx: int
    time: int
    price: float
    hiro: float
    tide_otm: float


def find_pivots(bars: list[dict], hiro_at, tide_at) -> tuple[list[Pivot], list[Pivot]]:
    """因果摆动极值：左侧 10 根内为极值，右侧 2 根确认（[工程口径]：后两根的高/低都未越过，且第 2 根收盘回落/回升）。
    hiro_at / tide_at：time → 该分钟累计值（None 则跳过）。"""
    hs, ls = [], []
    n = len(bars)
    for i in range(PIVOT_LEFT, n - PIVOT_RIGHT):
        b = bars[i]
        left = bars[i - PIVOT_LEFT:i]
        right = bars[i + 1:i + 1 + PIVOT_RIGHT]
        h, t = hiro_at(b["time"]), tide_at(b["time"])
        if h is None or t is None:
            continue
        if b["high"] >= max(x["high"] for x in left) and all(x["high"] < b["high"] for x in right) \
                and right[-1]["close"] < b["close"]:
            hs.append(Pivot(i, b["time"], b["high"], h, t))
        if b["low"] <= min(x["low"] for x in left) and all(x["low"] > b["low"] for x in right) \
                and right[-1]["close"] > b["close"]:
            ls.append(Pivot(i, b["time"], b["low"], h, t))
    return hs, ls


def detect_hiro_wall_divergence(high_pivots: list[Pivot], low_pivots: list[Pivot], state: dict) -> dict:
    s = state
    if miss := _missing(s, ["spot"]):
        return _res("unavailable", missing=miss)
    degraded = _missing(s, ["total_net_gex", "vol_trigger"])
    if degraded:  # 无法判定正/负 Gamma 区间：本轮跳过，但检测器保持运行
        return _degraded(degraded)
    if s["total_net_gex"] <= 0.0 or s["spot"] < s["vol_trigger"]:
        return _res("ok", detail="负 Gamma / VT 下方：逆势背离关闭")
    # HIRO 衰竭：A=相对 60m 波动率回落；B=5m 流量萎缩。任一可算即可，两者都缺才降级该侧。
    a_ok = not _missing(s, ["hiro_std_60m"])
    b_ok = not _missing(s, ["hiro_5m", "mean_abs_hiro_5m"])
    degraded = []

    def side_ready(pivots, wall, z_cond):
        if len(pivots) < 2:
            return False
        miss = _missing(s, [wall, "vwap_z"]) + ([] if (a_ok or b_ok) else ["hiro_std_60m/hiro_5m"])
        degraded.extend(m for m in miss if m not in degraded)
        return not miss

    def weak(p2, p1, sign):
        a = a_ok and (p2.hiro < p1.hiro - 0.15 * s["hiro_std_60m"] if sign < 0 else p2.hiro > p1.hiro + 0.15 * s["hiro_std_60m"])
        b = b_ok and abs(s["hiro_5m"]) < 0.2 * s["mean_abs_hiro_5m"]
        return a or b

    if side_ready(high_pivots, "call_wall", None) and not s.get("suppress_top"):
        p1, p2 = high_pivots[-2], high_pivots[-1]
        if (10 <= (p2.min_idx - p1.min_idx) <= 90
                and abs(p2.price - s["call_wall"]) / s["spot"] <= 0.0025
                and s["vwap_z"] >= 2.0
                and p2.price > p1.price
                and weak(p2, p1, -1)
                and p2.tide_otm <= p1.tide_otm):
            return _res("ok", {"signal": "BEARISH_CALL_WALL_DIVERGENCE", "direction": "down", "wall": s["call_wall"],
                               "vwap_z": round(s["vwap_z"], 2), "p1": p1.time, "p2": p2.time})
    if side_ready(low_pivots, "put_wall", None):
        p1, p2 = low_pivots[-2], low_pivots[-1]
        if (10 <= (p2.min_idx - p1.min_idx) <= 90
                and abs(p2.price - s["put_wall"]) / s["spot"] <= 0.0025
                and s["vwap_z"] <= -2.0
                and p2.price < p1.price
                and weak(p2, p1, 1)
                and p2.tide_otm >= p1.tide_otm):
            return _res("ok", {"signal": "BULLISH_PUT_WALL_DIVERGENCE", "direction": "up", "wall": s["put_wall"],
                               "vwap_z": round(s["vwap_z"], 2), "p1": p1.time, "p2": p2.time})
    if degraded:
        return _degraded(degraded, suppressed_top=bool(s.get("suppress_top")))
    return _res("ok", suppressed_top=bool(s.get("suppress_top")))


# ---------------- 5.3 ----------------
def pin_score(r_top3_oi: float, spot: float, k_pin: float, em_1sd: float, min_of_day: int,
              gex_pctl: float | None = None) -> dict:
    """规格 5.3：0.30·clip((R_top3−0.15)/0.35·100) + 0.25·100·exp(−2((S−K)/EM)²) + 0.25·100·(m/390)^1.5
    + 0.20·100·P30d(GEX+(K_pin))。gex_pctl ∈ [0,1] = K_pin 处正 GEX 在近 30 日分布中的分位；
    缺失（历史未积累）时第 4 项为 None，沿用旧口径最高 80 分并标 formula_incomplete。"""
    t1 = 0.30 * float(np.clip((r_top3_oi - 0.15) / 0.35 * 100.0, 0.0, 100.0))
    t2 = 0.25 * 100.0 * float(np.exp(-2.0 * (abs(spot - k_pin) / em_1sd) ** 2)) if em_1sd > 0 else 0.0
    t3 = 0.25 * 100.0 * (min_of_day / 390.0) ** 1.5
    if gex_pctl is not None and np.isfinite(gex_pctl):
        t4 = 0.20 * 100.0 * float(np.clip(gex_pctl, 0.0, 1.0))
        return {"score": t1 + t2 + t3 + t4, "terms": [t1, t2, t3, t4], "max": 100.0, "formula_incomplete": False}
    return {"score": t1 + t2 + t3, "terms": [t1, t2, t3, None], "max": 80.0, "formula_incomplete": True}


def detect_charm_bid_and_eod_pin(state: dict, min_of_day: int) -> dict:
    if state.get("has_pm_catalyst"):
        return _res("suspended", detail="当日有预定事件，冻结")
    if min_of_day < 240:
        return _res("ok", detail="13:30 ET 前不判定")
    out, child, missing = [], [], []      # child：每个在窗口内的子项状态，单子项缺数据不拖垮整个检测器
    if 240 <= min_of_day <= 360:
        need = ["chex_15m_usd", "chex_p80", "total_net_gex", "iv_30m_diff", "spot", "vwap"]
        miss = _missing(state, need)
        if miss:
            child.append("insufficient_sample" if miss == ["chex_p80"] else "unavailable")
            missing += miss
        else:
            child.append("ok")
            if (state["chex_15m_usd"] > 0 and state["chex_15m_usd"] >= state["chex_p80"] and state["total_net_gex"] >= 0.0
                    and state["iv_30m_diff"] <= 0.0 and state["spot"] >= state["vwap"]):
                out.append({"signal": "BULLISH_AFTERNOON_CHARM_BID", "direction": "up",
                            "dealer_passive_buy_15m_usd": round(state["chex_15m_usd"], 0),
                            "charm_neutral_pivot": state.get("charm_zero_strike")})
    if 300 <= min_of_day <= 380:
        miss = _missing(state, ["k_pin", "k_pin_gex", "pin_score"])
        if miss:
            child.append("unavailable")
            missing += miss
        else:
            child.append("ok")
            if state["k_pin_gex"] > 0.0 and state["pin_score"] >= 70.0:
                out.append({"signal": "EOD_HIGH_CONVICTION_PIN", "pin_strike": state["k_pin"],
                            "pin_score": round(state["pin_score"], 1),
                            "aligned_with_max_pain": state["k_pin"] == state.get("max_pain"), "formula_incomplete": True})
    if not child or "ok" in child:   # 至少一个子项可算 → 运行；其余缺项记入 degraded
        extra = {"degraded": sorted(set(missing))} if missing else {}
        return {"status": "ok", "signal": out[0] if out else None, "signals": out, "missing": missing, **extra,
                **({"detail": "降级运行：缺 " + "、".join(sorted(set(missing)))} if missing else {})}
    status = "unavailable" if "unavailable" in child else "insufficient_sample"
    return {"status": status, "signal": None, "signals": [], "missing": missing}


# ---------------- 5.4 ----------------
def detect_vanna_crush(state: dict) -> dict:
    s = state
    if miss := _missing(s, ["vex_1vol_usd", "spot"]):     # 硬性：Vanna 总量 + 现价
        return _res("unavailable", missing=miss)
    degraded = _missing(s, ["iv_15m_diff_pts", "avg_5m_stock_dollar_vol", "vwap"])
    if degraded:
        return _degraded(degraded)
    if s["iv_15m_diff_pts"] <= -2.0 and s["vex_1vol_usd"] < 0.0:
        buy = (-s["vex_1vol_usd"]) * abs(s["iv_15m_diff_pts"])
        if s["avg_5m_stock_dollar_vol"] > 0 and buy >= 0.15 * s["avg_5m_stock_dollar_vol"] and s["spot"] > s["vwap"]:
            return _res("ok", {"signal": "BULLISH_VANNA_CRUSH_RALLY", "direction": "up",
                               "iv_crush_pts": round(s["iv_15m_diff_pts"], 2), "est_dealer_buyback_usd": round(buy, 0)})
    return _res("ok")


WHALE_SWEEP_UNAVAILABLE = _res("unavailable", missing=["sweep_fills"])


def cluster_sweeps(fills, watermark_ms):
    """Full session snapshot. ts_ms is Unix time, prior_vol excludes the first fill.
    Wait for the full 50 ms parent window before releasing a cluster.
    """
    groups = {}
    seen = set()
    for f in sorted(fills, key=lambda x: x["ts_ms"]):
        required = ("symbol", "id", "d_full", "size", "premium", "is_multileg", "is_exempt", "d_strict", "lambda")
        if missing := _missing(f, required):
            raise ValueError(", ".join(missing))
        if not (f.get("exchange") or f.get("has_iso") or f.get("condition") in ("S", "b", "d")):
            raise ValueError("exchange or ISO required")
        for field in ("size", "premium", "lambda"):
            if type(f[field]) not in (float, int) or not np.isfinite(f[field]) or f[field] < 0:
                raise ValueError(field)
        key = (f["symbol"], f["d_full"])
        uid = (key, f["id"])
        if uid in seen or f["ts_ms"] > watermark_ms:
            continue
        seen.add(uid)
        batches = groups.setdefault(key, [])
        if not batches or f["ts_ms"] - batches[-1][0]["ts_ms"] > 50:
            batches.append([])
        batches[-1].append(f)

    parents = []
    for batches in groups.values():
        for batch in batches:
            first = batch[0]
            if first["ts_ms"] + 50 > watermark_ms:
                continue
            size = sum(f["size"] for f in batch)
            if size <= 0 or any(f["size"] <= 0 for f in batch):
                continue
            venues = {f.get("exchange") for f in batch if f.get("exchange")}
            iso = any(f.get("has_iso") or f.get("condition") in ("S", "b", "d") for f in batch)
            if not iso and len(venues) < 2:
                continue
            if any(f["is_multileg"] or f["is_exempt"] or "f" <= (f.get("condition") or "") <= "t"
                   or f["d_strict"] != 1 for f in batch):
                continue
            if _missing(first, ("is_call",)):
                raise ValueError("is_call")
            premium = sum(f["premium"] for f in batch)
            if not iso and premium < 25000:
                continue
            parents.append(dict(first, cluster_id=f"{first['symbol']}:{first['ts_ms']}:{first['id']}",
                                total_size=size, premium=premium, has_iso=bool(iso), exch_count=len(venues),
                                weighted_lambda=sum(f["size"] * f["lambda"] for f in batch) / size))
    return sorted(parents, key=lambda x: x["ts_ms"])


def detect_whale_opening_sweep(c, z_prem, min_of_day):
    if min_of_day < 5 or min_of_day >= 380:
        return _res("suspended")
    keys = ("symbol", "is_call", "is_multileg", "is_exempt", "has_iso", "exch_count", "d_strict",
            "weighted_lambda", "delta", "dte", "total_size", "oi_t1", "prior_vol", "premium", "richness")
    if miss := _missing(c, keys):
        return _res("unavailable", missing=miss)
    if status := _zstat(z_prem):
        return _res(status, missing=["sweep_prem_5m"])
    invalid = [k for k in ("exch_count", "d_strict", "weighted_lambda", "delta", "dte",
                           "total_size", "oi_t1", "prior_vol", "premium", "richness")
               if type(c[k]) not in (float, int) or not np.isfinite(c[k])]
    if invalid:
        return _res("unavailable", missing=invalid)
    existing = c["oi_t1"] + c["prior_vol"]
    if (not c["is_multileg"] and not c["is_exempt"] and (c["has_iso"] or c["exch_count"] >= 3)
            and c["d_strict"] == 1 and c["weighted_lambda"] >= .85
            and .15 <= abs(c["delta"]) <= .45 and 5 <= c["dte"] <= 60
            and min(c["oi_t1"], c["prior_vol"]) >= 0 and c["total_size"] * 5 > 6 * existing
            and c["premium"] >= 100000 and z_prem["z"] >= 3.5 and c["richness"] > 0):
        return _res("ok", dict(signal=("BULLISH" if c["is_call"] else "BEARISH") + "_WHALE_OPENING_SWEEP",
                               direction="up" if c["is_call"] else "down", contract=c["symbol"],
                               cluster_id=c.get("cluster_id"), premium_usd=c["premium"], size=c["total_size"],
                               oi_t1=c["oi_t1"], size_vs_existing_oi=round(c["total_size"] / max(existing, 1), 2),
                               exch_count=c["exch_count"], richness=c["richness"], tod_z=round(z_prem["z"], 2),
                               oi_status="PENDING", proxy_mode=bool(c.get("proxy_mode", False)),
                               venue_verified=bool(c.get("venue_verified", not c.get("proxy_mode", False)))))
    return _res("ok")


def confirm_overnight_oi(alerts, oi_by_contract):
    """One session and ticker. Never infer zero from a missing OCC row."""
    groups = {}
    for a in alerts:
        if not isinstance(a, dict) or not a.get("contract") or a.get("cluster_id") is None:
            continue
        groups.setdefault(a["contract"], {})[a["cluster_id"]] = a
    updates = {}
    for contract, rows in groups.items():
        if any(type(a.get(k)) not in (int, float) or not np.isfinite(a[k]) or a[k] < 0
               for a in rows.values() for k in ("oi_t1", "size")):
            continue
        oi = oi_by_contract.get(contract)
        bases = {a["oi_t1"] for a in rows.values()}
        if type(oi) not in (int, float) or not np.isfinite(oi) or oi < 0 or len(bases) != 1:
            continue
        qty = sum(a["size"] for a in rows.values())
        delta = oi - bases.pop()
        status = "OI-CONFIRMED POSITION" if 5 * delta >= 3 * qty else "INTRADAY TURNOVER NOISE"
        updates[contract] = dict(oi_status=status, delta_oi_actual=delta, sum_q_sweep=qty)
    return updates
