"""分时段基线：docs/specs/module3-5-surface-signals.md §4（规格 5.0 图 390/383/393/396/373）。

- 78 个 5 分钟桶，W = 20；Y = ln(X+1)（非负）或 Y = X（带符号）；μ = Median，σ = 1.4826·MAD + ε。
- 样本不足 W 天 → insufficient_sample（不采用原文代码 (0,1) 回退）。
- 噪音带：σ̄ = (1/14)Σ|C_{t−j,HH:MM}/O_{t−j,9:30} − 1|（[裁切推断] 分母）；
  Upper = max(O_t, C_{t−1})·(1+σ̄)，Lower = min(O_t, C_{t−1})·(1−σ̄)。
- 隔离锁：09:30–09:35（保守 09:45）与 15:50–16:00。
"""
from __future__ import annotations

import numpy as np

W_DAYS = 20             # 图 373
N_BUCKETS = 78          # 图 396
MAD_K = 1.4826
EPS = 1e-6
NOISE_DAYS = 14
MIN_DAYS_FLOOR = 2      # 冷启动临时基线的绝对下限：≥ 2 个交易日即可运行（满 W 天自动回到规格口径）
RTH_OPEN_SOD = 9 * 3600 + 30 * 60


def minute_of_day(sod_label: int) -> int:
    """分钟末标注（09:31 → 0）→ 自 09:30 起的分钟序号 0–389。"""
    return (int(sod_label) - RTH_OPEN_SOD) // 60 - 1


def bucket_of(min_of_day: int) -> int:
    return min(max(int(min_of_day) // 5, 0), N_BUCKETS - 1)


def transform(x: float, log_transform: bool) -> float:
    return float(np.log1p(max(x, 0.0))) if log_transform else float(x)


def robust_stats(hist: list[float]) -> tuple[float, float]:
    a = np.asarray(hist, dtype=float)
    med = float(np.median(a))
    return med, float(MAD_K * np.median(np.abs(a - med))) + EPS


def tod_z(value: float | None, hist: list[float] | None, *, log_transform: bool, w: int = W_DAYS,
          min_samples: int | None = None) -> dict:
    """hist：同一桶过去若干交易日的**原始** X（按时间升序），取最近 w 个。
    min_samples：冷启动期可选的临时基线（< w 天但 ≥ min_samples 天，至少 2）。默认 None = 规格口径（必须满 w 天）；
    启用后结果带 provisional=True / samples，由检测器写入触发记录，不冒充满样本 Z。"""
    def valid(x):
        return isinstance(x, (int, float, np.number)) and np.isfinite(x) and (not log_transform or x >= 0)

    hist = [h for h in (hist if hist is not None else [])[-w:] if valid(h)]
    info = {"samples": len(hist), "need": w, "raw": float(value) if valid(value) else None}
    if not valid(value):
        return {"status": "unavailable", "z": None, **info}
    need = w if min_samples is None else max(MIN_DAYS_FLOOR, min(int(min_samples), w))
    if len(hist) < need:
        # Sparse data can describe the observed bucket, never authorize an extreme-Z alert.
        return {"status": "insufficient_sample", "z": None, **info,
                "raw_median": float(np.median(hist)) if hist else None}
    med, sd = robust_stats([transform(h, log_transform) for h in hist])
    return {"status": "ok", "z": (transform(value, log_transform) - med) / sd, "median": med, "mad_std": sd,
            **({"provisional": True} if len(hist) < w else {}), **info}


def quarantine(min_of_day: int, conservative: bool = False) -> bool:
    return min_of_day < (15 if conservative else 5) or min_of_day >= 380


def _sod(t: int) -> int:
    return int(t) % 86400


def noise_area(today_bars: list[dict], prev_days: list[list[dict]], prev_close: float | None, min_days: int | None = None) -> dict:
    """prev_days：之前的交易日（升序）各自的 1m K 线；取最近 14 天。逐分钟上下界。"""
    rth = lambda bs: [b for b in bs if RTH_OPEN_SOD + 60 <= _sod(b["time"]) <= 16 * 3600]  # noqa: E731
    hist = [rth(d) for d in prev_days[-NOISE_DAYS:]]
    need = NOISE_DAYS if min_days is None else max(MIN_DAYS_FLOOR, min(int(min_days), NOISE_DAYS))   # 默认规格 14 天；冷启动可降到 ≥ 2
    today = rth(today_bars)
    if not today or _sod(today[0]["time"]) != RTH_OPEN_SOD + 60 or prev_close is None:
        return {"status": "unavailable", "detail": "缺当日开盘或前收", "series": []}
    o_t = today[0]["open"]
    hi_anchor, lo_anchor = max(o_t, prev_close), min(o_t, prev_close)
    per_min: dict[int, list[float]] = {}
    for d in hist:
        if not d:
            continue
        o = d[0]["open"]
        if o <= 0 or _sod(d[0]["time"]) != RTH_OPEN_SOD + 60:
            continue
        for b in {_sod(x["time"]): x for x in d}.values():
            per_min.setdefault(_sod(b["time"]), []).append(abs(b["close"] / o - 1.0))
    series = []
    for b in today:
        xs = per_min.get(_sod(b["time"]))
        if not xs or len(xs) < need:
            continue
        sig = float(np.mean(xs))
        series.append({"time": b["time"], "sigma_bar": sig, "upper": hi_anchor * (1 + sig), "lower": lo_anchor * (1 - sig),
                       "days": len(xs)})
    # 也给出全天曲线（未来分钟），供前端预画
    full = []
    for sod in sorted(per_min):
        if len(per_min[sod]) < need:
            continue
        sig = float(np.mean(per_min[sod]))
        full.append({"sod": sod, "sigma_bar": sig, "upper": hi_anchor * (1 + sig), "lower": lo_anchor * (1 - sig)})
    return {"status": "ok" if series and series[-1]["time"] == today[-1]["time"] else "insufficient_sample", "days": len(hist),
            "open": o_t, "prev_close": prev_close, "series": series, "curve": full,
            "provisional": need < NOISE_DAYS and len(hist) < NOISE_DAYS,
            "latest": series[-1] if series and series[-1]["time"] == today[-1]["time"] else None}


def bucket_values(bars: list[dict], metric_of_bar) -> dict[int, float]:
    """把 1m 序列按 5 分钟桶求和（metric_of_bar(b) → 数值或 None）。"""
    out: dict[int, float] = {}
    for b in bars:
        sod = _sod(b["time"])
        if not (RTH_OPEN_SOD + 60 <= sod <= 16 * 3600):
            continue
        v = metric_of_bar(b)
        if v is None:
            continue
        k = bucket_of(minute_of_day(sod))
        out[k] = out.get(k, 0.0) + float(v)
    return out

    
def q_scores(volatility, closes, option_z, weekly_returns, bounds=None):
    """Equal-weight option Z, 5/20/60-session risk-adjusted momentum and same-week t.
    Bounds are inclusive. No strategy thresholds are assumed by default.
    """
    from math import erf, sqrt

    def score(z, signed=False):
        if z is None or not np.isfinite(z):
            return {"status": "insufficient_sample", "value": None}
        v = erf(z / sqrt(2))
        return {"status": "ok", "value": 5 * v if signed else 2.5 * (1 + v)}

    option = {"status": "unavailable", "value": None}
    keys = ("dex", "flowratio", "rr25_change", "near_call_change")
    if all(option_z.get(k) is not None for k in keys):
        option = score(np.mean([option_z[k] for k in keys]))
    momentum = score(None)
    if len(closes) >= 61 and min(closes[-61:]) > 0:
        r = np.diff(np.log(closes[-61:]))
        sigma = np.std(r, ddof=1)
        if sigma > EPS:
            momentum = score(np.mean([r[-n:].sum() / (sigma * sqrt(n)) for n in (5, 20, 60)]))
    season = score(None)
    if len(weekly_returns) >= 10:
        w = weekly_returns[-10:]
        sd = np.std(w, ddof=1)
        if sd > 0:
            season = score(np.mean(w) * sqrt(10) / sd, True)
    out = dict(option=option, volatility=volatility, momentum=momentum, seasonality=season)
    blocked = []
    for k, limits in (bounds or {}).items():
        if (k not in out or out[k].get("status") != "ok" or out[k].get("value") is None
                or not isinstance(limits, (list, tuple)) or len(limits) != 2
                or not all(isinstance(x, (int, float)) and np.isfinite(x) for x in limits)
                or not limits[0] <= out[k]["value"] <= limits[1]):
            blocked.append(k)
    out["gate"] = {"enabled": bool(bounds), "allow": not blocked, "blocked": blocked}
    return out
