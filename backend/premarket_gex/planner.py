"""飞升 / 下坠雷达、条件偏向、埋伏卡片与 6 类分支（纯函数）。只做买方单腿（买 Call / 买 Put）。

步长距离：d_up = (CW − S)/step，d_dn = (S − PW)/step，d_flip = (S − FLIP)/step（无 FLIP 记 0），d_mag = (MAG − S)/step。

规格未写明、由本实现补充的口径（集中列在这里，便于复核）：
- 「上方正 GEX 共振」：S 上方 3 步内有显著正峰；「上方近端正 GEX 阻挡」：S 上方 2 步内有显著正峰。
- 「下方近端负 GEX 占比 / 负 GEX 真空」：[S − 3·step, S] 内负 NetGEX 绝对值占比。
- 雷达打分（0–100）：飞升 = 50·min(上/下空间比 / 3, 1) + 50·pos_ratio，下坠 = 50·min(下/上空间比 / 3, 1) + 50·(1 − pos_ratio)，
  每多命中 1 条 +10，封顶 100。
- 偏向的空间不对称加分：每多 1 步 +6，封顶 18；NEGATIVE 的 −12 区间分按 S 相对 FLIP 加给多或空（无 FLIP 各 +6）。
- 价位精度：入场 / 止损 / 目标对齐行权价网格，FLIP 精确到 0.1。TP2 不早于 TP1。
- 推荐合约的 Δ 用当日参考价重算（快照 Δ 仍是前收口径）；盘前期权没有报价时价差条件无法校验，退回只按 Δ 选，
  并标 liquidity_checked = false。
"""
from __future__ import annotations

import math
from datetime import date

from premarket_gex.calculator import Contract, Structure, _peaks, bs_delta, share_negative

GRID_EPS = 1e-9


def _r(x: float | None, nd: int = 2) -> float | None:
    return None if x is None else round(float(x), nd)


def distances(st: Structure) -> dict:
    S, step, n = st.spot, st.step, st.nodes
    cw, pw, flip, mag = n.get("CALL"), n.get("PUT"), n.get("FLIP"), n.get("MAG")
    return {"d_up": None if cw is None else (cw - S) / step, "d_dn": None if pw is None else (S - pw) / step,
            "d_flip": 0.0 if flip is None else (S - flip) / step, "d_mag": None if mag is None else (mag - S) / step}


def _near_peak(st: Structure, lo: float, hi: float) -> bool:
    return any(lo < p.k <= hi for p in _peaks([s for s in st.strikes if st.window[0] <= s.k <= st.window[1]]))


def radar(st: Structure, quote_source: str) -> dict:
    out = {"rocket": None, "drop": None}
    n, S, step = st.nodes, st.spot, st.step
    cw, pw, flip = n.get("CALL"), n.get("PUT"), n.get("FLIP")
    pr = st.regime.get("pos_ratio")
    if quote_source == "FALLBACK" or cw is None or pw is None or pr is None:
        return out
    d = distances(st)
    d_up, d_dn, d_flip, d_mag = d["d_up"], d["d_dn"], d["d_flip"], d["d_mag"] or 0.0
    above_flip = flip is None or S >= flip   # 无 FLIP：不以 FLIP 设限
    below_flip = flip is not None and S < flip
    resonance_up = _near_peak(st, S, S + 3 * step)
    block_up = _near_peak(st, S, S + 2 * step)
    neg_below = share_negative(st.strikes, S - 3 * step, S) or 0.0
    rk = [
        ("下墙托底+上墙开阔", 0 <= d_dn <= 2.4 and d_up >= 2.5 and d_up / max(d_dn, 0.5) >= 1.5 and d_mag > 0),
        ("紧贴上墙蓄势", 0 <= d_up <= 1.0 and pr >= 0.55 and above_flip and resonance_up),
        ("突破上墙挤压", S > cw and (flip is None or S > flip) and pr >= 0.60),
        ("正 Gamma 主升走廊", pr >= 0.72 and (flip is None or S > flip) and d_up >= 2.5),
        ("纯负 Gamma 逼空走廊", below_flip and d_up >= 5.0 and d_mag >= 2.0 and not block_up),
    ]
    dr = [
        ("下墙深度倒挂", bool(st.flags.get("pw_inverted")) and (pw - S) / step >= 2.0 and below_flip and neg_below > 0.65),
        ("Flip 下方滑梯", d_flip <= -1.5 and pr <= 0.35 and (d_dn >= 3.0 or (S - pw) / S >= 0.03)),
        ("顶墙受压+下方真空", 0 <= d_up <= 0.6 and d_dn >= 2.0 and neg_below > 0.60),
        ("下墙破位陷阱", below_flip and (1 - pr) >= 0.70 and 0 <= d_dn <= 1.0),
        ("磁吸封顶+负 Gamma 真空", 0 <= d_mag <= 0.5 and d_dn >= 1.6 and neg_below > 0.60),
    ]
    hit_r = [name for name, ok in rk if ok]
    hit_d = [name for name, ok in dr if ok]
    if hit_r:
        asym = d_up / max(d_dn, 0.5) if d_dn >= 0 else 3.0
        sc = 50 * min(max(asym, 0) / 3, 1) + 50 * pr + 10 * (len(hit_r) - 1)
        out["rocket"] = {"score": int(min(100, round(sc))), "reasons": hit_r}
    if hit_d:
        asym = d_dn / max(d_up, 0.5) if d_up >= 0 else 3.0
        sc = 50 * min(max(asym, 0) / 3, 1) + 50 * (1 - pr) + 10 * (len(hit_d) - 1)
        out["drop"] = {"score": int(min(100, round(sc))), "reasons": hit_d}
    return out


def bias(st: Structure) -> dict:
    bull, rng, bear = 33.0, 34.0, 33.0
    d = distances(st)
    n, S = st.nodes, st.spot
    flip = n.get("FLIP")
    if d["d_up"] is not None and d["d_dn"] is not None:
        diff = d["d_up"] - d["d_dn"]
        if diff > 0:
            bull += min(18.0, 6 * diff)
        else:
            bear += min(18.0, 6 * -diff)
    if flip is not None:
        if S > flip:
            bull += 8
        elif S < flip:
            bear += 10
        if abs(d["d_flip"]) <= 0.35:
            rng += 6
    reg = st.regime.get("label")
    if reg == "POSITIVE":
        rng += 12
    elif reg == "NEGATIVE":
        rng -= 12
        if flip is None:
            bull, bear = bull + 6, bear + 6
        elif S >= flip:
            bull += 12
        else:
            bear += 12
    if d["d_mag"] is not None and abs(d["d_mag"]) <= 0.35 and reg == "POSITIVE":
        rng += 10
    if st.flags.get("pw_inverted"):
        bear += 12
        bull -= 8
    v = [max(0.0, x) for x in (bull, rng, bear)]
    tot = sum(v) or 1.0
    pct = [round(100 * x / tot) for x in v]
    pct[1] += 100 - sum(pct)
    return {"bull": pct[0], "range": pct[1], "bear": pct[2]}


def triggers(st: Structure) -> tuple[float | None, float | None]:
    ks = sorted({s.k for s in st.strikes})
    S, flip = st.spot, st.nodes.get("FLIP")
    up = min((k for k in ks if k > S + GRID_EPS), default=None)
    dn = max((k for k in ks if k < S - GRID_EPS), default=None)
    if flip is not None and flip > S and (up is None or flip < up):
        up = flip
    if flip is not None and flip < S and (dn is None or flip > dn):
        dn = flip
    return up, dn


def _rr(entry, sl, tp):
    if None in (entry, sl, tp):
        return None
    return abs(tp - entry) / max(abs(entry - sl), 1e-6)


def _leg(kind: str, label: str, side: str, entry, sl, tp1, tp2, text: str, visible: bool = True) -> dict:
    if side == "CALL" and tp2 is not None and tp1 is not None:
        tp2 = max(tp1, tp2)
    if side == "PUT" and tp2 is not None and tp1 is not None:
        tp2 = min(tp1, tp2)
    return {"kind": kind, "label": label, "side": side, "entry": _r(entry), "sl": _r(sl), "tp1": _r(tp1), "tp2": _r(tp2),
            "rr_t1": _r(_rr(entry, sl, tp1)), "rr_t2": _r(_rr(entry, sl, tp2)), "trigger": text, "visible": visible and entry is not None}


def opportunities(st: Structure) -> list[dict]:
    n, S, step = st.nodes, st.spot, st.step
    cw, pw, flip, mag, sup = n.get("CALL"), n.get("PUT"), n.get("FLIP"), n.get("MAG"), n.get("SUP")
    up, dn = triggers(st)
    inv = bool(st.flags.get("pw_inverted"))
    f = lambda x: "—" if x is None else f"{x:g}"  # noqa: E731
    out = []
    pull = max([x for x in (sup, mag, flip, dn) if x is not None and x < S], default=None)
    if pull is not None:
        out.append(_leg("pullback_call", "回踩 Call", "CALL", pull, pull - step, up or pull + step,
                        cw if cw and cw > pull else pull + 2 * step, f"回踩 {f(pull)} 守住买 Call"))
    brk = up   # 严格在现价上方（不用已越过的 CW + 1 步）
    if brk is not None:
        out.append(_leg("breakout_call", "突破/续强 Call", "CALL", brk, brk - step, brk + step,
                        cw if cw and cw > brk + step else brk + 2 * step, f"突破 {f(brk)} 回踩企稳买 Call"))
    rej = cw if cw is not None and cw > S else up
    if rej is not None:
        below = [x for x in (mag, flip, sup) if x is not None and x < rej - step]
        out.append(_leg("reject_put", "受阻 Put", "PUT", rej, rej + step, rej - step, max(below) if below else rej - 2 * step,
                        f"反弹至 {f(rej)} 受阻买 Put"))
    if dn is not None:
        out.append(_leg("breakdown_put", "破位 Put", "PUT", dn, dn + step, dn - step,
                        dn - 2 * step if inv or pw is None else max(pw, dn - 2 * step), f"跌破 {f(dn)} 反抽不过买 Put"))
    g_dn = max((k for k in grid(st) if k < S - GRID_EPS), default=None)
    if g_dn is not None:   # 近端观察区 [down_t1, down_trig]：收复 down_trig 回踩守住
        t1 = g_dn - step
        out.append(_leg("dip_call", "抄底 Call", "CALL", g_dn, t1, g_dn + step, g_dn + 2 * step,
                        f"观察区 {f(t1)}–{f(g_dn)}：收复 {f(g_dn)} 回踩守住看 {f(g_dn + step)} → {f(g_dn + 2 * step)}"))
    if pw is not None:
        out.append(_leg("defend_call", "防守 Call", "CALL", pw, pw - step, pw + step, flip if flip and flip > pw + step else pw + 2 * step,
                        f"回落 Put Wall {f(pw)} 守住买 Call", visible=not inv))
    return out


def risk_switch(st: Structure) -> dict:
    up, dn = triggers(st)
    flip, S = st.nodes.get("FLIP"), st.spot
    on = flip if flip is not None and flip > S else up
    off = flip if flip is not None and flip < S else dn
    return {"risk_on": _r(on), "risk_off": _r(off)}


def grid(st: Structure) -> list[float]:
    return sorted({s.k for s in st.strikes})


def tp2_target(st: Structure, entry: float, tp1: float, long: bool) -> float:
    """TP2 指向结构目标（多：CW → RES；空：PW → SUP），限制在 entry ± 4 步与 1σ（spot ± move_abs）内，
    对齐行权价网格，且严格越过 TP1（≠ TP1）。"""
    n, S, step = st.nodes, st.spot, st.step
    sg = 1 if long else -1
    cands = [n.get("CALL"), n.get("RES")] if long else [n.get("PUT"), n.get("SUP")]
    tgt = next((x for x in cands if x is not None and sg * (x - tp1) > GRID_EPS), None)
    if tgt is None:
        tgt = entry + sg * 2 * step
    caps = [entry + sg * 4 * step]
    if st.vol.get("move_abs"):
        caps.append(S + sg * st.vol["move_abs"])
    cap = min(caps) if long else max(caps)
    v = min(tgt, cap) if long else max(tgt, cap)
    ks = grid(st)
    snapped = (max((k for k in ks if k <= v + GRID_EPS), default=v) if long
               else min((k for k in ks if k >= v - GRID_EPS), default=v))
    if sg * (snapped - tp1) <= GRID_EPS:   # 严格越过 TP1
        snapped = tp1 + sg * step
    return snapped


def plan_card(st: Structure, quote_source: str, allowed: dict | None = None) -> dict:
    """allowed = {"rocket": bool, "drop": bool}：全池雷达 Top 5 筛选结果（None = 不筛，单测 / 单只用）。"""
    n, S, step = st.nodes, st.spot, st.step
    cw, pw, flip, mag = n.get("CALL"), n.get("PUT"), n.get("FLIP"), n.get("MAG")
    rd = radar(st, quote_source)
    if allowed is not None:
        rd = {k: (v if allowed.get(k) else None) for k, v in rd.items()}
    b = bias(st)
    up, dn = triggers(st)
    raw = radar(st, quote_source)
    rocket, drop = rd["rocket"], rd["drop"]
    if rocket and drop:   # 同时命中：分高者为准
        rocket, drop = (rocket, None) if rocket["score"] >= drop["score"] else (None, drop)
    range_dom = False
    if rocket or b["bull"] > b["bear"] + 4:
        direction = "LONG"
    elif drop or b["bear"] > b["bull"] + 4:
        direction = "SHORT"
    else:
        range_dom = True
        if flip is not None:
            direction = "LONG" if S >= flip else "SHORT"
        else:   # 无 FLIP：朝磁吸方向
            direction = "LONG" if mag is None or mag >= S else "SHORT"
    ks = grid(st)
    g_up = min((k for k in ks if k > S + GRID_EPS), default=None)   # 现价上方最近网格位（严格 > S）
    g_dn = max((k for k in ks if k < S - GRID_EPS), default=None)   # 现价下方最近网格位（严格 < S）
    if direction == "LONG":
        entry = g_up
        sl = None if entry is None else min(dn if dn is not None else entry - step, entry - step)
        tp1 = None if entry is None else entry + step
        text = f"5 分钟收于 {entry:g} 上方且回踩守住买多，先看 {tp1:g}" if entry is not None else None
    else:
        entry = g_dn
        sl = None if entry is None else max(up if up is not None else entry + step, entry + step)
        tp1 = None if entry is None else entry - step
        text = f"5 分钟收于 {entry:g} 下方且反抽不过买空，先看 {tp1:g}" if entry is not None else None
    tp2 = None if entry is None else tp2_target(st, entry, tp1, direction == "LONG")
    rr1, rr2 = _rr(entry, sl, tp1), _rr(entry, sl, tp2)
    narrow = mag is not None and abs(S - mag) <= 0.35 * step and b["range"] >= 35
    dom = max(b["bull"], b["bear"], b["range"])
    hit = bool(rocket or drop)
    if entry is None:
        grade = None
    elif narrow or (rr1 is not None and rr1 < 0.75):
        grade = "C"
    elif hit and rr2 is not None and rr2 >= 1.5:
        grade = "A+"
    elif rr2 is not None and rr2 >= 1.2 and dom >= 42:
        grade = "A"
    elif rr2 is not None and rr2 >= 0.8:
        grade = "B"
    else:
        grade = "C"
    return {"direction": direction, "is_range_dominant": range_dom, "entry": _r(entry), "sl": _r(sl), "tp1": _r(tp1),
            "tp2": _r(tp2), "rr_t1": _r(rr1), "rr_t2": _r(rr2), "grade": grade, "trigger_text": text,
            "narrow_magnet": narrow, "radar": {"rocket": rocket, "drop": drop}, "radar_raw": raw, "bias": b,
            "up_trig": _r(up), "down_trig": _r(dn), "grid_up": _r(g_up), "grid_dn": _r(g_dn), **risk_switch(st)}


def trigger_status(card: dict, spot: float | None) -> str | None:
    e, t1, d = card.get("entry"), card.get("tp1"), card.get("direction")
    if spot is None or e is None or d is None:
        return None
    sg = 1 if d == "LONG" else -1
    if t1 is not None and sg * (spot - t1) >= 0:
        return "已越首目标·不追"
    return "已触发" if sg * (spot - e) >= 0 else "等待触发"


def pick_contract(contracts: list[Contract], direction: str, spot: float, T: float) -> dict | None:
    want_call = direction == "LONG"
    rows = []
    for c in contracts:
        if c.is_call != want_call:
            continue
        dl = bs_delta(spot, c.strike, T, c.iv, c.is_call)
        if dl is None or not 0.35 <= abs(dl) <= 0.55:
            continue
        bid, ask = c.bid or 0.0, c.ask or 0.0
        quoted = bid > 0 and ask > 0 and ask >= bid
        mid = (bid + ask) / 2 if quoted else None
        spread = (ask - bid) / max(mid, 0.05) if quoted else None
        rows.append((c, dl, mid, spread))
    if not rows:
        return None
    liquid = [r for r in rows if r[3] is not None and r[3] <= 0.15]
    pool, checked = (liquid, True) if liquid else (rows, False)
    c, dl, mid, spread = min(pool, key=lambda r: (abs(abs(r[1]) - 0.45), r[3] if r[3] is not None else 9))
    return {"code": c.code, "expiry": c.expiry, "strike": c.strike, "type": "CALL" if c.is_call else "PUT",
            "mid_price": _r(mid), "iv": _r(c.iv, 4), "delta": _r(dl, 3), "spread_pct": _r(spread, 3),
            "liquidity_checked": checked}


def contract_label(sym: str, c: dict | None) -> str | None:
    if not c:
        return None
    try:
        e = date.fromisoformat(c["expiry"]).strftime("%m/%d")
    except (TypeError, ValueError):
        e = c.get("expiry") or ""
    px = "—" if c.get("mid_price") is None else f"${c['mid_price']:.2f}"
    iv = "—" if c.get("iv") is None else f"{c['iv'] * 100:.0f}%"
    return f"{sym} {e} ${c['strike']:g}{c['type'][0]} {px} | IV {iv} | Δ {abs(c['delta']):.2f}"


def watch_low(st: Structure) -> dict | None:
    """潜在低点观察区：Put Wall 下方一步到 Put Wall；倒挂时取 S 下方最深的加速区。"""
    pw, step, S = st.nodes.get("PUT"), st.step, st.spot
    if pw is not None and pw < S:
        return {"from": _r(pw - step), "to": _r(pw), "basis": "Put Wall"}
    acc = [a for a in st.nodes.get("ACC") or [] if a < S]
    if acc:
        return {"from": _r(min(acc) - step), "to": _r(min(acc)), "basis": "负 GEX 加速区"}
    return None


def open_branches(st: Structure, card: dict) -> list[str]:
    up, dn = card.get("up_trig"), card.get("down_trig")
    n = st.nodes
    f = lambda x: "—" if x is None else f"{x:g}"  # noqa: E731
    return [f"高开站上 {f(up)}：看 CW {f(n.get('CALL'))} 方向，回踩 {f(up)} 不破可跟多；冲 CW 受阻减仓",
            f"平开在 {f(dn)}–{f(up)} 之间：{'正 Gamma 钉住，区间高抛低吸' if st.regime.get('label') == 'POSITIVE' else '等方向选择，破哪边跟哪边'}；"
            f"磁吸 {f(n.get('MAG'))}",
            (f"低开跌破 {f(dn)}：反抽不过 {f(dn)} 跟空，下方无 PW 托底，下看 SUP {f(n.get('SUP'))} / ACC {f(_near_acc(st))}"
             if st.flags.get("pw_inverted") else f"低开跌破 {f(dn)}：反抽不过 {f(dn)} 跟空，下看 PW {f(n.get('PUT'))}")]


def _near_acc(st: Structure) -> float | None:
    below = [a for a in st.nodes.get("ACC") or [] if a < st.spot]
    return max(below) if below else None


def finite(x) -> bool:
    return isinstance(x, (int, float)) and math.isfinite(x)
