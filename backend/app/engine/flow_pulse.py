"""Flow Pulse 四门因果评分（任务说明 1.txt）：`TREND_IGNITION ⚡` / `REVERSAL_CONFIRMED ↺`。

只读观察，不接任何交易接口；严禁使用未来帧（只看 ts <= 当前帧）。
输入 generations = 按时间升序的快照帧：
    {"ts": 秒, "spot": float, "events": [本帧新增成交 {"ts","right":"C"|"P","side":"ask"|"bid"|None,
                                          "premium": $, "contracts": n, "strike": K, "sweep": bool}]}
analytics = {"net_gex": 美元/1%（<0 即负 Gamma）, "gamma_state": "unknown"|"non_negative"|"negative"（缺省按 net_gex 推断，
             缺 net_gex = unknown，绝不当作非负）, "full_tape_active": bool, "mins_to_close": float,
             "top_nodes": [Top-3 GEX 行权价], "call_wall"/"put_wall": 可选, "micro": 可选 Liq/Flex 共振查询结果,
             "pt_scale": 点数门槛缩放系数，缺省 1（见 pt_scale()）}

阈值集中在下方常量区。**基于 SPX 0DTE 标定，换标的/换券商须重新观察。**
"""
from __future__ import annotations

from dataclasses import dataclass

WARMUP_S = 60.0
FAST_WINDOW_S, FAST_TOL_S, FAST_MAX_SPAN_S = 60.0, 35.0, 90.0
FAST_SCALE_ABOVE_S = FAST_MAX_SPAN_S   # 锚帧跨度 > 90s 才按 60/span 折算（1.txt 第 21–26 行；审计 P1-03 改回 90s）
FAST_BAND, ATM_BAND, WIDE_BAND = 0.006, 0.004, 0.010
PULSE_BUCKET_MS = 300_000
TAIL_MINUTES = 60.0
STATIC_CAP_NORMAL, STATIC_CAP_TAIL, D3M_CAP = 11, 5, 14
BID_MIN_DIFF, BID_RATIO = 120_000.0, 1.2
NEAR_NODE = 0.0020
BOUNCE_MIN = 1.5
COUNTER_TREND_PT, TREND_ALIGNED_PT = 4.0, 2.5
CHASE_PT, CHASE_PT_SOFT = 10.0, 9.0
BREAKDOWN_PT = -6.0
IGN_SCORE, IGN_MARGIN = 65, 20
REV_SCORE, REV_MARGIN = 60, 18
NODE_PT, CAUTION_CALL_PT = 5.0, 7.0
PT_REF = 6000.0                  # 点数门槛的标定价位：其他标的按 现货 / 6000 缩放成等价百分比
SPX_FAMILY = ("SPX", "SPXW")     # 保持原绝对点数
MAX_LOG, MAX_MARKERS = 50, 400
# 单边上涨日回踩（2026-12-17）：只作只读遥测（trend_day_pullback_eligible），**不再取消 Call 追高硬抑制**（审计 P0-03：
# 1.txt 第 58–61 行规定 Call 位移 ≥10pt 一律拦截、≥9pt 且非负 Gamma 或尾盘也拦截）。点数门槛乘 pt_scale；只用评估时刻及之前的数据。
TREND_DAY_WAIVER = False         # 保留常量供回归对照；状态机不读取
TD_RISE_PT, TD_POS_MIN = 15.0, 0.70
TD_PULLBACK_PT, TD_PB_FROM_S, TD_PB_TO_S = 4.0, 600.0, 2700.0   # 10–45 分钟前的回踩 ≥ 4pt
TD_SCORE, TD_ALIGNED, TD_MARGIN, TD_MOVE_CAP_PT = 70, 3, 25, 22.0


def pt_scale(ticker: str, spot: float | None) -> float:
    """点数门槛（1.5 / 2.5 / 4 / 5 / 6 / 7 / 9 / 10pt）的缩放系数：SPX = 1，其余 = 现货 / 6000。"""
    return 1.0 if ticker.upper() in SPX_FAMILY or not spot else float(spot) / PT_REF

# (逐笔源 full_tape, 采样快照源 sampled)
PARAMS = {
    "g1_ratio_full": (0.30, 0.45), "g2_ratio_full": (0.17, 0.25), "g2_d3m_full": (0.17, 0.25),
    "inflect_min": (0.07, 0.10), "g3_band_full": (0.22, 0.35), "g4_near_node_ratio": (0.10, 0.15),
}


def _p(name: str, full: bool) -> float:
    return PARAMS[name][0 if full else 1]


def _sgn(ev: dict) -> int:
    """主动方向：Call 买 / Put 卖 = +1（看多）；Put 买 / Call 卖 = −1；无法定方向 = 0。"""
    side, right = ev.get("side"), ev.get("right")
    if side not in ("ask", "bid") or right not in ("C", "P"):
        return 0
    return 1 if (right == "C") == (side == "ask") else -1


def _events(gens, t0: float, t1: float, spot: float, band: float):
    lo, hi = spot * (1 - band), spot * (1 + band)
    for g in gens:
        if g["ts"] <= t0:            # 帧内成交不晚于帧时刻：整帧都在窗口之前
            continue
        for e in g.get("events") or ():
            ts = e.get("ts", g["ts"])
            if t0 < ts <= t1 and lo <= float(e.get("strike", spot)) <= hi:
                yield e


def _ratio(evs) -> tuple[float, float, float]:
    """(净主动权利金, 已分类权利金, 占比)。"""
    net = cls = 0.0
    for e in evs:
        s = _sgn(e)
        if s:
            p = float(e.get("premium") or 0.0)
            net += s * p
            cls += p
    return net, cls, (net / cls if cls > 0 else 0.0)


def gamma_state(a: dict) -> str:
    """Gamma 三态：显式 gamma_state 优先；否则 net_gex 缺失 = unknown，<0 = negative，其余 non_negative。"""
    st = a.get("gamma_state")
    if st in ("unknown", "non_negative", "negative"):
        return st
    g = a.get("net_gex")
    if g is None:
        return "unknown"
    return "negative" if g < 0 else "non_negative"


def _aligned(v: float, side: str) -> float:
    return max(v if side == "C" else -v, 0.0)


def _fast(gens, t, spot):
    """最近 60s 快流与量能加速度（与方向无关，两侧共用）。"""
    # 严格 60 秒：取最接近 t−60s 的锚帧（容差内），实际跨度超过 65s 按 60/span 线性折算回 60 秒
    cand = [g for g in gens if g["ts"] >= t - FAST_WINDOW_S - FAST_TOL_S]
    ref = min(cand, key=lambda g: abs(g["ts"] - (t - FAST_WINDOW_S))) if cand else gens[0]
    span = max(t - ref["ts"], 1.0)
    evs = list(_events(gens, t - span, t, spot, FAST_BAND))
    net, cls, ratio = _ratio(evs)
    scale = FAST_WINDOW_S / span if span > FAST_SCALE_ABOVE_S else 1.0
    rate60 = sum(float(e.get("contracts") or 0) for e in evs) * scale / FAST_WINDOW_S
    # 基线紧接快窗之前、不与之相交：(t−span−300, t−span]；覆盖不足或为 0 → 加速项未就绪（None，不给分）
    b_hi = t - span
    covered = gens[0]["ts"] <= b_hi - 300 + 10.0
    rate5m = sum(float(e.get("contracts") or 0) for e in _events(gens, b_hi - 300, b_hi, spot, FAST_BAND)) / 300.0
    accel = rate60 / rate5m if covered and rate5m > 0 else None
    return {"fast_net_60s": net * scale, "fast_ratio": ratio, "vol_accel": accel, "fast_span_s": span}


def _gate1(fast, side, full):
    a_ratio, a_net, accel = _aligned(fast["fast_ratio"], side), _aligned(fast["fast_net_60s"], side), fast["vol_accel"]
    full_r = _p("g1_ratio_full", full)
    pts = min(16, round(min(a_ratio, full_r) / full_r * 16))
    amt = 8 if a_net >= 150_000 else 5 if a_net >= 60_000 else 3 if a_net >= 20_000 else 1 if a_net > 0 else 0
    acc = 0 if accel is None else 6 if accel >= 1.5 else 4 if accel >= 1.15 else 2 if accel >= 0.9 else 0
    return (pts + amt + acc) if a_ratio > 0 else 0


def _ratio_at(gens, t, spot):
    return _ratio(_events(gens, t - 300, t, spot, ATM_BAND))[2]


def _gate2(r_now, d3, side, full, tail):
    cap = STATIC_CAP_TAIL if tail else STATIC_CAP_NORMAL
    full_r, full_d = _p("g2_ratio_full", full), _p("g2_d3m_full", full)
    d3_pts = 0 if d3 is None else min(D3M_CAP, round(_aligned(d3, side) / full_d * D3M_CAP))      # 历史未观测：不授予拐点分
    return min(25, min(cap, round(_aligned(r_now, side) / full_r * cap)) + d3_pts)


def _ratio_hist(gens, t, lag=180.0):
    """ratio_5m(t − lag)：用 <= t − lag 的最后现货作 ATM 中心；没有该时点现货（早于开盘 / 缺历史）→ None（区分未观测与 0）。"""
    hist = [g for g in gens if g["ts"] <= t - lag and g.get("spot")]
    if not hist:
        return None
    return _ratio_at(gens, t - lag, hist[-1]["spot"])


def _band_imb(gens, t, spot) -> float:
    bull = bear = 0.0
    for e in _events(gens, t - 600, t, spot, WIDE_BAND):
        s, n = _sgn(e), float(e.get("contracts") or 0)
        if s > 0:
            bull += n
        elif s < 0:
            bear += n
    tot = bull + bear
    return (bull - bear) / tot if tot >= 20 else 0.0


def _near_level(spot, a) -> bool:
    """靠近 Top-3 GEX 节点或 Call / Put 墙（≤ 0.20%）。"""
    ks = [*(a.get("top_nodes") or ()), *(a[w] for w in ("call_wall", "put_wall") if a.get(w) is not None)]
    return any(abs(spot - k) / spot <= NEAR_NODE for k in ks)


def _bid_telemetry(gens, t, spot, fast_net, a, bounce_up, scale) -> dict:
    """非对称 Bid 卖单遥测（3m）。封顶 / 托底成立条件（三选一）：
    卖 > 1.2×买 且差额 ≥ $120k；Bid 扫单 ≥ 2 档；Bid 扫单 ≥ 1 档且「现货贴近墙 / 节点，且该扫单行权价距该墙 / 节点 ≤ 5pt」。
    Gamma 三态：只有可靠非负才免 Put Bid 反弹校验；unknown / negative 都要求 bounce ≥ 1.5pt。"""
    d3 = {"C": [0.0, 0.0], "P": [0.0, 0.0]}                       # right → [主动买, 主动卖] 权利金
    sw: dict[str, set] = {"C": set(), "P": set()}
    for e in _events(gens, t - 180, t, spot, WIDE_BAND):
        r, sd = e.get("right"), e.get("side")
        if r not in d3 or sd not in ("ask", "bid"):
            continue
        d3[r][sd == "bid"] += float(e.get("premium") or 0)
        if sd == "bid" and e.get("sweep"):
            sw[r].add(float(e["strike"]))
    near = _near_level(spot, a)
    lv = [k for k in (*(a.get("top_nodes") or ()), *(a[w] for w in ("call_wall", "put_wall") if a.get(w) is not None))
          if abs(spot - k) / spot <= NEAR_NODE]

    def near_sweep(r):
        return any(abs(k - L) <= NODE_PT * scale for k in sw[r] for L in lv)

    def heavy(r):
        buy, sell = d3[r]
        return bool((sell > BID_RATIO * buy and sell - buy >= BID_MIN_DIFF) or len(sw[r]) >= 2 or (near and near_sweep(r)))
    cap, floor = heavy("C"), heavy("P")
    gst = gamma_state(a)
    return {"d3_call_buy": d3["C"][0], "d3_call_sell": d3["C"][1], "d3_put_buy": d3["P"][0], "d3_put_sell": d3["P"][1],
            "call_bid_sweeps": len(sw["C"]), "put_bid_sweeps": len(sw["P"]), "near_level": near,
            "call_bid_cap": cap, "put_bid_floor": floor,
            "bear_bid_ask_confirm": bool(cap and (d3["P"][0] > 0 or fast_net < 0)),
            "gamma_state": gst,
            "bull_bid_safe": bool(floor and d3["C"][0] > 0 and fast_net > 0 and (gst == "non_negative" or bounce_up >= BOUNCE_MIN * scale))}


def _sweeps(gens, t, spot):
    c, p = set(), set()
    for e in _events(gens, t - 240, t, spot, WIDE_BAND):
        if e.get("sweep") and e.get("side") == "ask":
            (c if e.get("right") == "C" else p).add(float(e["strike"]))
    return len(c), len(p)


def _sweep_pts(n: int) -> int:
    return 10 if n >= 3 else 7 if n == 2 else 3 if n == 1 else 0


def _gate4(n, fast_ratio, bid, side, full, a, spot):
    score = _sweep_pts(n)
    if _aligned(fast_ratio, side) > 0:
        if side == "P" and bid["bear_bid_ask_confirm"]:
            score += 7
        if side == "C" and bid["bull_bid_safe"]:
            score += 6
        if gamma_state(a) == "negative":
            score += 5
        if any(abs(spot - k) / spot <= NEAR_NODE for k in a.get("top_nodes") or ()) and abs(fast_ratio) >= _p("g4_near_node_ratio", full):
            score += 5
    return min(20, score)


def _result(state: str, **kw) -> dict:
    return {"state": state, "safety": "OBSERVATION_ONLY", **kw}


def trend_day_check(ctx: dict | None, spot: float, t: float, sc: float) -> dict:
    """条件 A（单边上涨日：较开盘 ≥ +15pt、处于日内区间上部 ≥ 70%、当日累计期权净流为正即 Call 主导）与条件 B（10–45 分钟前存在 ≥ 4pt 回踩且回踩低点高于日低）。
    ctx = {"series": [(ts, spot)…] 09:30 起每分钟现货（含当前）, "net_day": 09:30 至今累计 Call−Put 净主动权利金}。"""
    out = {"a": False, "b": False, "rise": None, "pos": None, "pullback": None}
    series = [(ts, v) for ts, v in (ctx or {}).get("series") or () if ts <= t and v]
    if len(series) < 5:
        return out
    open_, hi, lo = series[0][1], max(v for _, v in series + [(t, spot)]), min(v for _, v in series + [(t, spot)])
    rise, pos = spot - open_, (spot - lo) / max(hi - lo, 1e-9)
    net = ctx.get("net_day", 0.0) > 0
    out.update(rise=rise, pos=pos, a=rise >= TD_RISE_PT * sc and pos >= TD_POS_MIN and net)
    peak, dd, low_at = None, 0.0, None
    for ts, v in series:
        if not t - TD_PB_TO_S <= ts <= t - TD_PB_FROM_S:
            continue
        peak = v if peak is None else max(peak, v)
        if peak - v > dd:
            dd, low_at = peak - v, v
    out["pullback"] = dd
    out["b"] = dd >= TD_PULLBACK_PT * sc and low_at is not None and low_at > lo
    return out


def _trigger(path: str, score: int, margin: int, need_score: int, need_margin: int, blocked: dict) -> dict:
    """离触发还差什么（供状态芯片）：分数缺口、分差缺口、其余未满足条件的代码。不参与评分。"""
    return {"path": path, "score_gap": max(0, need_score - score), "margin_gap": max(0, need_margin - margin),
            "blockers": [k for k, v in blocked.items() if v]}


def calculate_flow_pulse(generations: list[dict], analytics: dict | None) -> dict:
    a = analytics or {}
    if not generations or len(generations) < 2 or generations[-1]["ts"] - generations[0]["ts"] < WARMUP_S:
        return _result("WARMING", detail="热身不足 60 秒或不足 2 帧")
    gens = generations
    t = gens[-1]["ts"]
    spot_series = [(g["ts"], g["spot"]) for g in gens if g.get("spot")]
    if not spot_series:
        return _result("NEUTRAL", detail="无有效现货")
    spot = spot_series[-1][1]
    full = bool(a.get("full_tape_active"))
    mins_to_close = a.get("mins_to_close")
    tail = mins_to_close is not None and mins_to_close <= TAIL_MINUTES
    gst = gamma_state(a)
    short_gamma = gst == "negative"

    anchor = next((s for ts, s in spot_series if ts >= t - 600), spot_series[0][1])
    move = spot - anchor
    last5 = [s for ts, s in spot_series if ts >= t - 300] or [spot]
    sc = float(a.get("pt_scale") or 1.0)
    fast = _fast(gens, t, spot)
    r_now = _ratio_at(gens, t, spot)
    r_hist = _ratio_hist(gens, t)
    d3m = None if r_hist is None else r_now - r_hist
    imb = _band_imb(gens, t, spot)
    sweeps = dict(zip("CP", _sweeps(gens, t, spot)))
    bounces = {"C": spot - min(last5), "P": max(last5) - spot}
    bid = _bid_telemetry(gens, t, spot, fast["fast_net_60s"], a, bounces["C"], sc)
    scores, parts = {}, {}
    for side in ("C", "P"):
        g1, g2 = _gate1(fast, side, full), _gate2(r_now, d3m, side, full, tail)
        g3 = min(25, round(_aligned(imb, side) / _p("g3_band_full", full) * 25))
        g4 = _gate4(sweeps[side], fast["fast_ratio"], bid, side, full, a, spot)
        scores[side] = g1 + g2 + g3 + g4
        parts[side] = {"g1": g1, "g2": g2, "g3": g3, "g4": g4, **fast, "ratio_5m": r_now, "signed_ratio_delta_3m": d3m,
                       "band_imb": imb, "sweeps": sweeps[side], "bear_bid_ask_confirm": bid["bear_bid_ask_confirm"],
                       "bull_bid_safe": bid["bull_bid_safe"], "bounce_pts": bounces[side]}
    lead = "C" if scores["C"] >= scores["P"] else "P"
    opp = "P" if lead == "C" else "C"
    lead_score, margin = scores[lead], abs(scores["C"] - scores["P"])
    L, O = parts[lead], parts[opp]
    aligned_gates = sum(1 for k, cap in (("g1", 30), ("g2", 25), ("g3", 25), ("g4", 20))
                        if L[k] >= 0.4 * cap and L[k] > O[k])
    base = {"lead_side": lead, "lead_score": lead_score, "margin": margin, "aligned_gates": aligned_gates,
            "scores": scores, "gates": parts, "spot": spot, "spot_move_window": move, "short_gamma": short_gamma,
            "tail_session": bool(tail), "full_tape_active": full, "params_basis": "SPX 0DTE 标定", "gamma_state": gst,
            "pt_scale": sc, "bid_telemetry": bid}

    counter = (lead == "C" and move <= -COUNTER_TREND_PT * sc) or (lead == "P" and move >= COUNTER_TREND_PT * sc)
    trend_aligned = (lead == "C" and move >= TREND_ALIGNED_PT * sc) or (lead == "P" and move <= -TREND_ALIGNED_PT * sc)
    inflect_ok = L["signed_ratio_delta_3m"] is not None and L["signed_ratio_delta_3m"] * (1 if lead == "C" else -1) >= _p("inflect_min", full)
    fast_agrees = L["g1"] > 0 and _aligned(L["fast_ratio"], lead) > 0

    if counter:
        fresh = O["g3"] > L["g3"] or L["g3"] <= 8 or abs(L["signed_ratio_delta_3m"] or 0.0) >= 0.40
        bid_bonus = 8 if (lead == "P" and L["bear_bid_ask_confirm"]) else 6 if (lead == "C" and L["bull_bid_safe"]) else 0
        fast_rev_lead = L["g1"] + L["g2"] + L["g4"] + bid_bonus
        fast_rev_opp = O["g1"] + O["g2"] + O["g4"]
        near_node = any(abs(spot - k) <= NODE_PT * sc for k in (a.get("top_nodes") or ())) or any(
            a.get(w) is not None and abs(spot - a[w]) <= NODE_PT * sc for w in ("call_wall", "put_wall"))
        support = bid_bonus > 0 or L["sweeps"] >= 1 or near_node
        fast_pivot = (O["g3"] > L["g3"] and fast_rev_lead >= 46 and fast_rev_lead - fast_rev_opp >= 16
                      and L["g1"] >= 18 and support)
        base["trigger"] = _trigger("reversal", lead_score, margin, REV_SCORE, REV_MARGIN, {
            "fast_not_aligned": not fast_agrees, "not_inflecting": not inflect_ok,
            "bounce_short": L["bounce_pts"] < BOUNCE_MIN * sc, "band_saturated": not fresh})
        confirmed = (fast_agrees and inflect_ok and L["bounce_pts"] >= BOUNCE_MIN * sc and fresh
                     and ((lead_score >= REV_SCORE and margin >= REV_MARGIN) or fast_pivot))
        if confirmed:
            return _result("REVERSAL_CONFIRMED", direction="up" if lead == "C" else "down",
                           fast_pivot_reversal=bool(fast_pivot), **base,
                           **_resonance("REVERSAL_CONFIRMED", lead, move, a))
        watch = fast_agrees and ((lead_score >= 46 and margin >= 12) or (fast_rev_lead >= 40 and fast_rev_lead - fast_rev_opp >= 12))
        if watch:
            reason = "late_reversal_10m_saturated" if (lead_score >= REV_SCORE and margin >= REV_MARGIN and not fresh) else None
            return _result("REVERSAL_WATCH", direction="up" if lead == "C" else "down", reason=reason, **base)
        return _result("NEUTRAL", **base)

    chase = lead == "C" and (move >= CHASE_PT * sc or (move >= CHASE_PT_SOFT * sc and (not short_gamma or tail)))
    if chase and a.get("trend_ctx"):          # 回踩信息只读遥测，不改 chase（审计 P0-03）
        td = trend_day_check(a["trend_ctx"], spot, t, sc)
        if td["a"] and td["b"] and lead_score >= TD_SCORE and aligned_gates >= TD_ALIGNED and margin >= TD_MARGIN \
                and move < TD_MOVE_CAP_PT * sc:
            base["trend_day_pullback_eligible"] = True
            base["trend_day"] = {k: td[k] for k in ("rise", "pos", "pullback")}
    breakdown_ok = lead != "P" or short_gamma or move <= BREAKDOWN_PT * sc
    moving = trend_aligned or (short_gamma and (L["vol_accel"] or 0.0) >= 1.15 and L["sweeps"] >= 2)
    base["trigger"] = _trigger("ignition", lead_score, margin, IGN_SCORE, IGN_MARGIN, {
        "gates_lt_3": aligned_gates < 3, "call_chase": chase, "put_breakdown": not breakdown_ok, "move_short": not moving})
    ignition = lead_score >= IGN_SCORE and margin >= IGN_MARGIN and aligned_gates >= 3 and not chase and breakdown_ok and moving
    if ignition:
        return _result("TREND_IGNITION", direction="up" if lead == "C" else "down", **base,
                       **_resonance("TREND_IGNITION", lead, move, a))
    if lead_score >= 50 and margin >= 14 and aligned_gates >= 2:
        reason = ("overextended_call_chase_suppressed" if chase else
                  "put_breakdown_not_ok" if not breakdown_ok else None)
        return _result("TREND_WATCH", direction="up" if lead == "C" else "down", reason=reason, **base)
    return _result("NEUTRAL", **base)


def _resonance(state: str, lead: str, move: float, a: dict) -> dict:
    """分支 C：与 Liq/Flex 共振分层。micro = evaluate_microstructure_resonance 的返回。"""
    micro = a.get("micro") or {}
    et_min = a.get("et_minute_of_day")      # 自 09:30 起分钟数；10:30 前 = < 60
    align = micro.get("alignment")
    crowded = bool(micro.get("flex_crowded"))
    tail = a.get("mins_to_close") is not None and a["mins_to_close"] <= TAIL_MINUTES
    caution = (align == "opposed" or (state == "REVERSAL_CONFIRMED" and et_min is not None and et_min < 60)
               or (state == "TREND_IGNITION" and tail and crowded) or (lead == "C" and state == "TREND_IGNITION"
                                                             and move >= CAUTION_CALL_PT * float(a.get("pt_scale") or 1.0)))
    if caution:
        return {"resonance_tier": "CAUTION_CONFLICT", "resonance_icon": "⚠"}
    if state == "REVERSAL_CONFIRMED" and align == "aligned":
        return {"resonance_tier": "REV_MICRO_CONFIRMED", "resonance_icon": "★"}
    return {"resonance_tier": "STANDARD", "resonance_icon": ""}


@dataclass
class FlowEventTracker:
    """TREND_IGNITION / REVERSAL_CONFIRMED 按 5 分钟分桶 + (state, direction) 去重；保留 50 条日志 / 400 条标记。"""
    log: list[dict] = None
    markers: list[dict] = None
    _seen: set = None

    def __post_init__(self):
        self.log, self.markers, self._seen = [], [], set()

    def offer(self, ts_ms: int, res: dict) -> dict | None:
        if res.get("state") not in ("TREND_IGNITION", "REVERSAL_CONFIRMED"):
            return None
        key = (int(ts_ms) // PULSE_BUCKET_MS, res["state"], res.get("direction"))
        if key in self._seen:
            return None
        self._seen.add(key)
        ev = {"ts_ms": int(ts_ms), "state": res["state"], "direction": res.get("direction"),
              "lead_score": res["lead_score"], "margin": res["margin"], "spot": res["spot"],
              "tier": res.get("resonance_tier"), "icon": res.get("resonance_icon", ""),
              "fast_pivot": bool(res.get("fast_pivot_reversal"))}
        if res.get("trend_day_pullback_eligible"):
            ev["trend_day_pullback_eligible"] = True
        g = (res.get("gates") or {}).get(res.get("lead_side"))
        if g:
            ev["gates"] = [g["g1"], g["g2"], g["g3"], g["g4"]]
        self.log = (self.log + [ev])[-MAX_LOG:]
        self.markers = (self.markers + [ev])[-MAX_MARKERS:]
        return ev


# ---------------- 附加只读遥测：OTM 翼部点火 ----------------
MID_OTM = (0.0045, 0.0110)       # 0.45%–1.10% 中虚值；> 1.10% 远虚值
WING_MULT, WING_MIN_USD, WING_ROTATION_USD = 2.0, 35_000.0, 25_000.0


def otm_wing_telemetry(generations: list[dict], analytics: dict | None = None) -> dict:
    """5m 内中虚值 / 远虚值 Call、Put 主动买增量较前 5m 的倍数。不改动主评分。
    新进入窗口且首帧即 ≥ $25k 的合约视为轮换（rotation），跳过防伪脉冲。"""
    a = analytics or {}
    if not generations or generations[-1]["ts"] - generations[0]["ts"] < WARMUP_S:
        return {"state": "WARMING", "safety": "OBSERVATION_ONLY"}
    t, spot = generations[-1]["ts"], generations[-1].get("spot")
    if spot is None or not spot > 0:
        return {"state": "NO_SPOT", "safety": "OBSERVATION_ONLY"}
    # (到期, right, strike) → 首帧时刻 / 首帧权利金 / 近 5m 买卖 / 前 5m 买；先剔除 > t 的未来成交再算首帧
    book: dict[tuple, list[float]] = {}
    for g in generations:
        if g["ts"] > t:
            continue
        for e in g.get("events") or ():
            ts, p = e.get("ts", g["ts"]), float(e.get("premium") or 0)
            if ts > t:
                continue
            c = book.setdefault((e.get("expiry"), e.get("right"), float(e["strike"])), [g["ts"], 0.0, 0.0, 0.0, 0.0])
            if g["ts"] == c[0]:
                c[1] += p
            if t - 300 < ts <= t:
                c[2] += p if e.get("side") == "ask" else 0.0
                c[3] += p if e.get("side") == "bid" else 0.0
            elif t - 600 < ts <= t - 300 and e.get("side") == "ask":
                c[4] += p
    out = {"state": "OK", "safety": "OBSERVATION_ONLY", "bands": {}}
    for right in ("C", "P"):
        # 归属边界按行权价固化：中虚值 [0.45%, 1.10%]（含 1.10%），远虚值 > 1.10%（严格）
        b_lo, b_mid = spot * MID_OTM[0], spot * MID_OTM[1]
        eps = 1e-9 * spot
        for name in ("mid", "far"):
            buy = sell = prev = 0.0
            for (_exp, r, k), (f_ts, f_prem, b5, s5, p5) in book.items():
                d = k - spot if r == "C" else spot - k                         # 只算虚值一侧
                inside = (b_lo - eps <= d <= b_mid + eps) if name == "mid" else d > b_mid + eps
                if r != right or not inside:
                    continue
                prev += p5
                if f_ts > t - 300 and f_prem >= WING_ROTATION_USD:             # 新进入窗口的轮换合约
                    continue
                buy, sell = buy + b5, sell + s5
            mult = buy / prev if prev > 0 else None
            # 前 5m 为 0：没有可比基线，2.0x 不成立——单列 new_active，不报命中
            out["bands"][f"{right}_{name}"] = {"buy_5m": buy, "prev_buy_5m": prev, "mult": mult, "net_buy": buy - sell,
                                              "baseline": "ok" if prev > 0 else "none",
                                              "new_active": bool(prev <= 0 and buy >= WING_MIN_USD and buy - sell > 0),
                                              "hit": bool(prev > 0 and buy >= WING_MULT * prev and buy >= WING_MIN_USD and buy - sell > 0)}
    b = out["bands"]
    spots = [g["spot"] for g in generations if g["ts"] >= t - 600 and g.get("spot")]
    falling = bool(spots) and spots[-1] < spots[0]
    short_gamma = gamma_state(a) == "negative"
    out["rally_otm_confirm"] = b["C_mid"]["hit"] or b["C_far"]["hit"]
    out["selloff_neg_gex"] = bool((b["P_mid"]["hit"] or b["P_far"]["hit"]) and short_gamma)
    out["bottom_mid_otm_accum"] = bool(b["C_mid"]["hit"] and falling)
    out["put_panic_warning"] = bool(b["P_far"]["hit"])
    return out


# ---------------- 适配器：flow_live 行 → generations ----------------
SIDE_MAP = {"at_ask": "ask", "above_ask": "ask", "at_bid": "bid", "below_bid": "bid"}   # 价内侧（mid / above_mid / below_mid）无主动方向


def generations_from_flow_rows(rows: list[dict], spot_at, *, t0: float, t1: float, frame_s: float = 10.0,
                               max_dte: int = 1) -> list[dict]:
    """flow_live payload 行（occurred_at / right / side at_ask|at_bid / premium_usd / min_strike_usd / contracts / has_sweep）
    → 按 frame_s 分帧的 generations。只使用 occurred_at ∈ (t0, t1] 的行；spot_at(ts) → 该时刻现货（因果）。
    多腿 / 非单腿期权（leg_count>1 或 strategy 非空）不进方向流。"""
    from datetime import datetime
    ev_by_frame: dict[int, list[dict]] = {}
    for r in rows:
        try:
            ts = datetime.fromisoformat(str(r["occurred_at"]).replace("Z", "+00:00")).timestamp()
        except (KeyError, ValueError):
            continue
        if not (t0 < ts <= t1) or r.get("asset_class") not in (None, "option"):
            continue
        if (r.get("min_dte") or 0) > max_dte or (r.get("leg_count") or 0) > 1 or r.get("strategy"):
            continue
        side = SIDE_MAP.get(r.get("side"))
        k = r.get("min_strike_usd")
        if r.get("right") not in ("C", "P") or k is None:
            continue
        ev_by_frame.setdefault(int((ts - t0) // frame_s), []).append(
            {"ts": ts, "right": r["right"], "side": side, "premium": float(r.get("premium_usd") or 0.0),
             "strike": float(k), "contracts": float(r.get("contracts") or 0.0), "sweep": bool(r.get("has_sweep"))})
    n = int((t1 - t0) // frame_s) + 1
    out = []
    for i in range(n):
        ts = min(t0 + (i + 1) * frame_s, t1)
        s = spot_at(ts)
        if s:
            out.append({"ts": ts, "spot": float(s), "events": ev_by_frame.get(i, [])})
    return out


# ---------------- 净流 3 分钟拐点（主图 ▲P潮拐头 / ◇Call平仓空） ----------------
TURN_WIN_MIN, TURN_MIN_USD = 3, 100_000.0


def net_flow_turns(rows: list[dict], t0: float, t1: float, *, min_usd: float = TURN_MIN_USD) -> list[dict]:
    """单腿 Put / Call 的分钟净主动流（at_ask − at_bid 权利金），3 分钟滚动和的**符号拐点**，只用 t1 之前已完成的分钟（因果）。
    - Put 3m 净流由正转负（Put 买盘退潮、峰值 ≥ min_usd）→ kind=P_TIDE_TURN_UP（▲P潮拐头，偏多）。
    - Call 3m 净流由正转负（买盘转卖盘平仓、峰值 ≥ min_usd）→ kind=CALL_CLOSE_SHORT（◇Call平仓空，中性偏空观察）。
    同一 kind 相邻事件至少隔 5 分钟。"""
    from datetime import datetime
    buckets: dict[str, dict[int, float]] = {"C": {}, "P": {}}
    for r in rows:
        try:
            ts = datetime.fromisoformat(str(r["occurred_at"]).replace("Z", "+00:00")).timestamp()
        except (KeyError, ValueError):
            continue
        if not (t0 < ts <= t1) or r.get("right") not in buckets or r.get("asset_class") not in (None, "option"):
            continue
        if (r.get("leg_count") or 0) > 1 or r.get("strategy"):
            continue
        side = SIDE_MAP.get(r.get("side"))
        if side is None:
            continue
        sgn = 1.0 if side == "ask" else -1.0
        m = int(ts // 60)
        buckets[r["right"]][m] = buckets[r["right"]].get(m, 0.0) + sgn * float(r.get("premium_usd") or 0.0)
    return turns_from_minutes(buckets, int(t1 // 60) - 1, min_usd=min_usd)      # 当前未走完的分钟不参与


def turns_from_minutes(buckets: dict[str, dict[int, float]], last_done: int, *, min_usd: float = TURN_MIN_USD) -> list[dict]:
    """{"C"|"P": {epoch 分钟: 净主动流}} → 拐点事件；只看 ≤ last_done 的分钟。"""
    out: list[dict] = []
    for right, kind in (("P", "P_TIDE_TURN_UP"), ("C", "CALL_CLOSE_SHORT")):
        b = buckets[right]
        if not b:
            continue
        lo = min(b)
        roll = {m: sum(b.get(k, 0.0) for k in range(m - TURN_WIN_MIN + 1, m + 1)) for m in range(lo + TURN_WIN_MIN - 1, last_done + 1)}
        peak, last_ev = 0.0, -10**9
        prev = None
        for m in sorted(roll):
            v = roll[m]
            if v > 0:
                peak = max(peak, v)
            elif prev is not None and prev > 0 and peak >= min_usd and m - last_ev >= 5:
                out.append({"ts_ms": (m + 1) * 60_000, "kind": kind, "right": right, "peak_usd": peak, "net_3m_usd": v})
                last_ev = m
            if v <= 0:
                peak = 0.0
            prev = v
    return sorted(out, key=lambda e: e["ts_ms"])
