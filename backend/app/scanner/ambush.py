"""埋伏结构标尺：单张卡片的纯函数计算（无 I/O，单元测试直接调用）。

输入口径（数据源分工，用户 12/11 指令）：
- 做市商分布 levels：夜航社 dealer-gex live（labels.levels_from_dealer_gex 统一结构）——FLIP / MAG / CW / PW / SUP / RES、净 GEX。
  不用 Moomoo 静态 OI-GEX。
- 现价 / 涨跌幅、5m / 15m K 线（IFVG）、期权链（Greeks 评级、推荐合约）：Moomoo OpenD。
- 流向偏置 flow_bias：夜航社 flow WebSocket（已订阅标的）→ 规格 2.3 HIRO 15m 窗口美元值；没有 → None（不参与）。
- 暗池：夜航社文档 / 接口未提供暗池（Dark Pool / Block 场外）数据 → dark_pool 恒为 None，前端隐藏。
- EM1d：模块 3 期望波动（今日收盘口径 em_1sd，美元）；没有 → None，相关兜底不启用。

以下规则（方向打分、枢轴选择、评级、情景权重）是本扫描器的展示规则，不是 docs/specs 规格信号，按用户指令定义：
- direction：因子 = 现价相对 FLIP（±1）、相对 MAG（±0.5）、HIRO 15m 符号（±1）、5m 趋势（最近 6 根收盘变化符号，±1）；
  合计 > 0 → LONG，< 0 → SHORT，= 0 → 跟随 FLIP 一侧（无 FLIP → LONG）。
- entry：LONG：现价在 FLIP 上方 → {FLIP, MAG, SUP} 中 ≤ 现价的最高者（回踩枢轴）；否则 FLIP（收复枢轴）。SHORT 镜像。
- sl：LONG：entry 下方最近的结构位（SUP / PW），若 EM1d 已知且距离 > 0.6·EM1d 或无结构位 → entry − 0.35·EM1d。SHORT 镜像。
- tp1 / tp2：LONG：entry 上方结构位（RES / CW / MAG）升序取前两个，不足用 entry + 0.6 / 1.0·EM1d 补。SHORT 镜像。
- rr = |tp1 − entry| / |entry − sl|，保留 1 位。
- status：见 trigger_status。
- grade：R:R ≥ 2 记 2 分、≥ 1.3 记 1 分；GEX 共振（LONG 且净 GEX > 0 且现价 > FLIP，或 SHORT 且净 GEX < 0）记 1 分；
  Greeks A+ 记 2 分、A 记 1 分。≥ 4 → A+，≥ 2 → A，否则 B。
- 情景权重：A = 顺方向延续，B = 反向，C = 区间钉住。原始分 A = 1 + 同向因子数，B = 1 + 反向因子数，
  C = 1 + [净 GEX > 0] + [|现价 − MAG| / 现价 < 0.2%]；归一化为百分比，输出 A、B（C 为余数）。
"""
from __future__ import annotations

from datetime import date

NEAR_PCT = 0.003


def _num(v):
    try:
        f = float(v)
        return f if f == f else None
    except (TypeError, ValueError):
        return None


def _lab(levels: dict, key: str):
    lab = (levels.get("labels") or {}).get(key) or {}
    return _num(lab.get("value"))


def trigger_status(direction: str, spot: float | None, entry: float | None) -> str | None:
    if spot is None or entry is None or entry <= 0:
        return None
    if direction == "LONG":
        if spot >= entry:
            return "已站上枢轴"
        return "临近触发位" if 0 < (entry - spot) / entry <= NEAR_PCT else "等待触发"
    if spot <= entry:
        return "已跌破枢轴"
    return "临近触发位" if 0 < (spot - entry) / entry <= NEAR_PCT else "等待触发"


def rr_of(entry, sl, tp1) -> float | None:
    if None in (entry, sl, tp1) or entry == sl:
        return None
    return round(abs(tp1 - entry) / abs(entry - sl), 1)


def resample(bars: list[dict], minutes: int) -> list[dict]:
    """1m（time = 美东挂钟分钟末秒）→ N 分钟 K 线（time = 桶末）。残缺 K 线跳过。"""
    out: dict[int, dict] = {}
    for b in bars:
        if b.get("ohlc_valid") is False or b.get("close") is None:
            continue
        k = -(-int(b["time"]) // (minutes * 60)) * minutes * 60
        o = out.get(k)
        if o is None:
            out[k] = {"time": k, "open": b["open"], "high": b["high"], "low": b["low"], "close": b["close"]}
        else:
            o["high"], o["low"], o["close"] = max(o["high"], b["high"]), min(o["low"], b["low"]), b["close"]
    return [out[k] for k in sorted(out)]


def detect_ifvg(bars: list[dict], lookback: int = 24) -> dict | None:
    """反转型 FVG：三根 K 线缺口（看涨 FVG：low[i] > high[i−2]；看跌：high[i] < low[i−2]），
    之后有收盘价穿越整个缺口（看涨缺口被收在下沿之下 → 看跌 IFVG；看跌缺口被收在上沿之上 → 看涨 IFVG）。
    只看最近 lookback 根；返回最近一次 {side, top, bottom, time}，没有 → None。"""
    n = len(bars)
    found = None
    for i in range(max(2, n - lookback), n):
        a, c = bars[i - 2], bars[i]
        if c["low"] > a["high"]:
            top, bot, kind = c["low"], a["high"], "bull_fvg"
        elif c["high"] < a["low"]:
            top, bot, kind = a["low"], c["high"], "bear_fvg"
        else:
            continue
        for j in range(i + 1, n):
            cl = bars[j]["close"]
            if kind == "bull_fvg" and cl < bot:
                found = {"side": "bear", "top": top, "bottom": bot, "time": bars[j]["time"]}
                break
            if kind == "bear_fvg" and cl > top:
                found = {"side": "bull", "top": top, "bottom": bot, "time": bars[j]["time"]}
                break
    return found


def pick_contract(chain_rows: list[dict], direction: str, today: date) -> dict | None:
    """chain_rows: [{expiry: date, strike, right, delta, bid, ask, volume, oi}]（Moomoo 链快照）。
    选 5–14 DTE、|Δ| ∈ [0.40, 0.55]、方向对应（LONG → C，SHORT → P）、bid > 0 的合约中相对点差最小者（同点差取成交量大者）。
    Greeks 评级：点差 ≤ 3% 且 OI ≥ 1000 → A+；点差 ≤ 6% → A；否则 B。"""
    want = "C" if direction == "LONG" else "P"
    cands = []
    for r in chain_rows:
        dte = (r["expiry"] - today).days
        d = _num(r.get("delta"))
        bid, ask = _num(r.get("bid")) or 0.0, _num(r.get("ask")) or 0.0
        if r["right"] != want or not (5 <= dte <= 14) or d is None or not (0.40 <= abs(d) <= 0.55) or bid <= 0 or ask <= bid:
            continue
        mid = (bid + ask) / 2
        cands.append({**r, "dte": dte, "mid": mid, "spread_pct": (ask - bid) / mid})
    if not cands:
        return None
    best = min(cands, key=lambda r: (round(r["spread_pct"], 4), -(r.get("volume") or 0)))
    sp, oi = best["spread_pct"], best.get("oi") or 0
    grade = "A+" if sp <= 0.03 and oi >= 1000 else "A" if sp <= 0.06 else "B"
    return {**best, "grade": grade}


def build_card(symbol: str, *, spot: float | None, change_pct: float | None, levels: dict | None,
               em1d: float | None = None, flow_bias: float | None = None, bars_5m: list[dict] | None = None,
               bars_15m: list[dict] | None = None, contract: dict | None = None, today: date | None = None) -> dict:
    lv = levels or {}
    flip = _num((lv.get("zero_gamma") or {}).get("value")) or _lab(lv, "FLIP")
    mag, cw, pw = _lab(lv, "MAG"), _lab(lv, "CW"), _lab(lv, "PW")
    sup, res = _lab(lv, "SUP"), _lab(lv, "RES")
    net_gex = _num((lv.get("totals") or {}).get("gex_usd_1pct"))
    base = {"symbol": symbol, "spot": spot, "change_pct": change_pct, "levels": {
        "FLIP": flip, "MAG": mag, "CW": cw, "PW": pw, "SUP": sup, "RES": res, "EM1d": em1d}, "net_gex": net_gex,
        "gex_source": lv.get("source"), "gex_asof": lv.get("snapshot_at") or lv.get("computed_at")}
    if spot is None or lv.get("status") != "ok" or flip is None and mag is None:
        return {**base, "status_code": "no_structure", "direction": None, "entry": None, "sl": None, "tp1": None,
                "tp2": None, "rr": None, "status": None, "tags": {}, "grade": None,
                "scenario_primary_pct": None, "scenario_secondary_pct": None,
                "detail": "无 dealer-gex 结构（休市不请求；盘中按 SCANNER_GEX_INTERVAL_SEC 拉取）" if lv.get("status") != "ok"
                else "无现价"}

    # ---- 方向打分 ----
    trend = None
    if bars_5m and len(bars_5m) >= 7:
        trend = bars_5m[-1]["close"] - bars_5m[-7]["close"]
    factors = {
        "flip": (1.0 if spot >= flip else -1.0) if flip is not None else 0.0,
        "mag": (0.5 if spot >= mag else -0.5) if mag is not None else 0.0,
        "flow": (1.0 if flow_bias > 0 else -1.0 if flow_bias < 0 else 0.0) if flow_bias is not None else 0.0,
        "trend": (1.0 if trend > 0 else -1.0 if trend < 0 else 0.0) if trend is not None else 0.0,
    }
    score = sum(factors.values())
    direction = "LONG" if score > 0 else "SHORT" if score < 0 else ("LONG" if factors["flip"] >= 0 else "SHORT")
    sgn = 1 if direction == "LONG" else -1

    # ---- 枢轴 / 止损 / 目标 ----
    pivots = [x for x in (flip, mag, sup if direction == "LONG" else res) if x is not None]
    if direction == "LONG":
        below = [x for x in pivots if x <= spot]
        entry = max(below) if flip is not None and spot >= flip and below else (flip if flip is not None else mag)
        stops = [x for x in (sup, pw) if x is not None and x < entry]
        sl_struct = max(stops) if stops else None
        targets = sorted({x for x in (res, cw, mag) if x is not None and x > entry})
    else:
        above = [x for x in pivots if x >= spot]
        entry = min(above) if flip is not None and spot <= flip and above else (flip if flip is not None else mag)
        stops = [x for x in (res, cw) if x is not None and x > entry]
        sl_struct = min(stops) if stops else None
        targets = sorted({x for x in (sup, pw, mag) if x is not None and x < entry}, reverse=True)
    if sl_struct is not None and (em1d is None or abs(entry - sl_struct) <= 0.6 * em1d):
        sl = sl_struct
    else:
        sl = entry - sgn * 0.35 * em1d if em1d else sl_struct
    tps = list(targets[:2])
    for k in (0.6, 1.0):
        if len(tps) >= 2 or not em1d:
            break
        cand = entry + sgn * k * em1d
        if not tps or sgn * (cand - tps[-1]) > 0:
            tps.append(cand)
    tp1 = tps[0] if tps else None
    tp2 = tps[1] if len(tps) > 1 else None
    rr = rr_of(entry, sl, tp1)

    # ---- 标签 ----
    ifvg = detect_ifvg(bars_5m or []) or detect_ifvg(bars_15m or [])
    tags = {
        "gex_regime": None if net_gex is None else ("正GEX钉住" if net_gex > 0 else "负GEX加速"),
        "ifvg": ifvg,
        "dark_pool": None,
        "greeks_grade": f"Greeks {contract['grade']}" if contract else None,
        "option_contract": (f"{symbol} {contract['expiry'].strftime('%m/%d')} ${contract['strike']:g}{contract['right']} "
                            f"${entry:.2f}") if contract else None,
    }

    # ---- 评级 ----
    pts = (2 if rr is not None and rr >= 2 else 1 if rr is not None and rr >= 1.3 else 0)
    resonance = net_gex is not None and (
        (direction == "LONG" and net_gex > 0 and flip is not None and spot > flip)
        or (direction == "SHORT" and net_gex < 0))
    pts += 1 if resonance else 0
    pts += {"A+": 2, "A": 1}.get(contract["grade"], 0) if contract else 0
    grade = "A+" if pts >= 4 else "A" if pts >= 2 else "B"

    # ---- 情景权重 ----
    agree = sum(1 for v in factors.values() if v * sgn > 0)
    disagree = sum(1 for v in factors.values() if v * sgn < 0)
    c = 1 + (1 if net_gex is not None and net_gex > 0 else 0) + (1 if mag and abs(spot - mag) / spot < 0.002 else 0)
    a, b = 1 + agree, 1 + disagree
    tot = a + b + c

    return {**base, "status_code": "ok", "direction": direction, "entry": entry, "sl": sl, "tp1": tp1, "tp2": tp2,
            "rr": rr, "status": trigger_status(direction, spot, entry), "tags": tags, "grade": grade,
            "factors": factors, "scenario_primary_pct": round(100 * a / tot), "scenario_secondary_pct": round(100 * b / tot),
            "contract": None if not contract else {k: (v.isoformat() if isinstance(v, date) else v)
                                                    for k, v in contract.items()}}
