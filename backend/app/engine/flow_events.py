"""流向事件（**非 docs/specs 规格信号**，界面上按「流向事件」单独标注口径）。

输入：/api/flow 的 series（HIRO 累计值，分钟末美东挂钟秒）。全部因果计算（只用当时及之前的数据）。

- FLOW_EXTREME_UP / FLOW_EXTREME_DOWN（流向异动）：单分钟 HIRO 增量 Δ 的稳健 z
  z = (Δ − median(Δ_prev)) / (1.4826 · MAD(Δ_prev))，|z| ≥ Z_EXTREME（Median/MAD 口径与 module3-5 基线一致）；
  样本不足 MIN_SAMPLES 分钟不判；同向事件至少间隔 EXTREME_GAP_MIN 分钟；按时间保留最先确认的 MAX_EXTREME 个。
- FLOW_TURN_UP / FLOW_TURN_DOWN（流向拐头）：15 分钟 HIRO 变化 S15 由负转正 / 由正转负，且翻转前这一段的 |S15| 峰值
  ≥ TURN_Z × 当日此前 |S15| 的中位数（典型摆幅）——过滤零轴附近的来回抖动；拐头事件至少间隔 TURN_GAP_MIN 分钟。
"""
from __future__ import annotations

import numpy as np

Z_EXTREME = 3.5
MIN_SAMPLES = 30
EXTREME_GAP_MIN = 10
MAX_EXTREME = 6
TURN_WINDOW = 15
TURN_Z = 1.0
TURN_GAP_MIN = 20

BASIS_EXTREME = f"非规格信号 · HIRO 1m 增量稳健 z（Median/MAD）|z|≥{Z_EXTREME}"
BASIS_TURN = f"非规格信号 · HIRO 15m 变化过零翻转，翻转前峰值 ≥{TURN_Z}×当日典型摆幅（|S15| 中位数）"


def _robust(x: np.ndarray) -> tuple[float, float]:
    med = float(np.median(x))
    mad = float(np.median(np.abs(x - med))) * 1.4826
    return med, mad


def closed_minutes(series: list[dict], now_wall: int) -> list[dict]:
    """只留已走完的分钟（time = 分钟末挂钟秒 ≤ now_wall）。实时序列的最后一点是正在形成的分钟，
    拿它算事件会「重绘」：分钟走完后事件可能消失。实时调用方先过这一层；回放（整日已收盘）不需要。"""
    return [s for s in series if int(s["time"]) <= now_wall]


def live_flow_events(series: list[dict], now_wall: int) -> list[dict]:
    """实时口径的流向事件：先剔除正在形成的分钟，再算（/api/signals 实时分支用）。"""
    return flow_events(closed_minutes(series, now_wall))


def flow_events(series: list[dict], key: str = "hiro_usd") -> list[dict]:
    """返回 [{time(分钟末挂钟秒), signal, direction, z|peak, basis}]，按时间升序。"""
    if not series:
        return []
    times = np.array([int(s["time"]) for s in series])
    cum = np.array([float(s.get(key) or 0.0) for s in series])
    d = np.diff(cum, prepend=0.0)
    out: list[dict] = []

    # ---- 异动 ----
    cand = []
    for i in range(MIN_SAMPLES, len(d)):
        med, mad = _robust(d[:i])
        if mad <= 0:
            continue
        z = (d[i] - med) / mad
        if abs(z) >= Z_EXTREME:
            cand.append((i, float(z)))
    kept: list[tuple[int, float]] = []
    for i, z in cand:
        if len(kept) >= MAX_EXTREME:
            break
        if any(np.sign(z) == np.sign(kz) and times[i] - times[k] < EXTREME_GAP_MIN * 60 for k, kz in kept):
            continue
        kept.append((i, z))
    for i, z in kept:
        up = z > 0
        out.append({"time": int(times[i]), "signal": "FLOW_EXTREME_UP" if up else "FLOW_EXTREME_DOWN",
                    "direction": "up" if up else "down", "z": round(z, 2), "delta_usd": round(float(d[i]), 2),
                    "basis": BASIS_EXTREME})

    # ---- 拐头 ----
    if len(cum) > TURN_WINDOW + MIN_SAMPLES:
        s15 = cum[TURN_WINDOW:] - cum[:-TURN_WINDOW]
        t15 = times[TURN_WINDOW:]
        last_turn = -10**12
        run_peak = 0.0
        for j in range(1, len(s15)):
            run_peak = max(run_peak, abs(s15[j - 1])) if np.sign(s15[j - 1]) == np.sign(s15[max(j - 2, 0)]) else abs(s15[j - 1])
            if np.sign(s15[j]) == np.sign(s15[j - 1]) or s15[j] == 0 or s15[j - 1] == 0 or j < MIN_SAMPLES:
                continue
            scale = float(np.median(np.abs(s15[:j])))
            if scale <= 0 or run_peak < TURN_Z * scale or t15[j] - last_turn < TURN_GAP_MIN * 60:
                continue
            up = s15[j] > 0
            out.append({"time": int(t15[j]), "signal": "FLOW_TURN_UP" if up else "FLOW_TURN_DOWN",
                        "direction": "up" if up else "down", "peak": round(run_peak / scale, 2), "basis": BASIS_TURN})
            last_turn = t15[j]
            run_peak = 0.0
    return sorted(out, key=lambda e: e["time"])
