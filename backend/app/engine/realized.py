"""实现波动率与波动率锥：docs/specs/module3-5-surface-signals.md §2.1（规格 3.2 图 260/300/269/263）、§3（σ_GK,30m）、§5.1（VWAP）。

- 日线 OHLC 由 1m K 线 RTH 部分聚合（标签 09:31–16:00；Open 取首根 RTH K 线，原文第 5 节）。
- YZ：σ = √(252[V_O + kV_C + (1−k)V_RS])，k = 0.34/(1.34 + (n+1)/(n−1))。
- GK：σ = √((252/n)Σ[½(ln H/L)² − (2ln2−1)(ln C/O)²])（[裁切推断] 尾项按 GK 原式）。
- 分钟级 GK：同式，年化系数 102060/n（[工程口径]）。
"""
from __future__ import annotations

import math

import numpy as np

from app.engine.clock import YEAR_MIN

WINDOWS = [5, 10, 20, 30, 60, 90]   # 图 260
YEAR_DAYS = 252
RTH_FIRST_LABEL = 9 * 3600 + 31 * 60   # 分钟末标注：09:31 = 09:30–09:31 那根
RTH_LAST_LABEL = 16 * 3600
GK_C = 2.0 * math.log(2.0) - 1.0


def _sod(t: int) -> int:
    return int(t) % 86400


def rth_bars(bars: list[dict]) -> list[dict]:
    return [b for b in bars if RTH_FIRST_LABEL <= _sod(b["time"]) <= RTH_LAST_LABEL]


def daily_ohlc(bars: list[dict]) -> dict | None:
    r = rth_bars(bars)
    if not r:
        return None
    return {"open": r[0]["open"], "high": max(b["high"] for b in r), "low": min(b["low"] for b in r),
            "close": r[-1]["close"], "bars": len(r)}


def yang_zhang(o: np.ndarray, h: np.ndarray, l: np.ndarray, c: np.ndarray, c_prev: np.ndarray) -> float | None:
    """n 个交易日（数组等长 n，c_prev 为各日前收）。"""
    n = len(o)
    if n < 2:
        return None
    oi = np.log(o / c_prev)
    ci = np.log(c / o)
    ui = np.log(h / o)
    di = np.log(l / o)
    v_o = np.sum((oi - oi.mean()) ** 2) / (n - 1)
    v_c = np.sum((ci - ci.mean()) ** 2) / (n - 1)
    v_rs = np.sum(ui * (ui - ci) + di * (di - ci)) / n
    k = 0.34 / (1.34 + (n + 1) / (n - 1))
    return float(np.sqrt(YEAR_DAYS * (v_o + k * v_c + (1 - k) * v_rs)))


def garman_klass(o, h, l, c, periods_per_year: float = YEAR_DAYS) -> float | None:
    o, h, l, c = (np.asarray(x, dtype=float) for x in (o, h, l, c))
    n = len(o)
    if n < 1:
        return None
    v = np.sum(0.5 * np.log(h / l) ** 2 - GK_C * np.log(c / o) ** 2)
    return float(np.sqrt(max(periods_per_year / n * v, 0.0)))


def minute_gk(bars: list[dict], last_n: int | None = None) -> float | None:
    """[工程口径] 1m K 线 GK，年化 102060/n。"""
    r = rth_bars(bars)
    if last_n is not None:
        r = r[-last_n:]
    r = [b for b in r if b["high"] > 0 and b["low"] > 0 and b["open"] > 0]
    if not r:
        return None
    return garman_klass([b["open"] for b in r], [b["high"] for b in r], [b["low"] for b in r],
                        [b["close"] for b in r], periods_per_year=YEAR_MIN)


def completed_5m_closes(bars: list[dict], rth_open: int, asof: int, session_bars: int) -> list[float]:
    """Take the latest contiguous run of completed RTH five-minute closes."""
    interval = 5 * 60
    cutoff = min(asof, rth_open + session_bars * interval)
    closes = {
        b["time"]: b["close"] for b in bars
        if rth_open < b["time"] <= cutoff and (b["time"] - rth_open) % interval == 0
        and b["close"] is not None and math.isfinite(b["close"]) and b["close"] > 0
    }
    if not closes:
        return []
    end = max(closes)
    result = []
    while end in closes:
        result.append(closes[end])
        end -= interval
    return result[::-1]


def realized_5m(closes, session_bars: int) -> dict[str, float] | None:
    """Annualize RV and bipower variation from completed five-minute RTH closes."""
    prices = np.asarray(closes, dtype=float)
    if prices.ndim != 1 or len(prices) < 3 or session_bars <= 0:
        return None
    if not np.isfinite(prices).all() or np.any(prices <= 0):
        return None

    returns = np.diff(np.log(prices))
    n = len(returns)
    periods_per_year = YEAR_DAYS * session_bars
    rv_var = float(np.dot(returns, returns)) * periods_per_year / n
    absolute = np.abs(returns)
    bpv_var = (math.pi / 2) * float(np.dot(absolute[:-1], absolute[1:])) * periods_per_year / (n - 1)
    jump_var = max(0.0, rv_var - bpv_var)
    return {"rv_5m": math.sqrt(rv_var), "bpv_5m": math.sqrt(bpv_var), "jump_5m": math.sqrt(jump_var),
            "jump_share": jump_var / rv_var if rv_var > 0 else 0.0}


def cone(days: list[dict]) -> dict:
    """days：按日期升序的日线 [{day, open, high, low, close}]。当前值 + 1 年滚动分位。"""
    n_days = len(days)
    if n_days < 2:
        return {"status": "insufficient_sample", "days": n_days, "windows": {}}
    o = np.array([d["open"] for d in days])
    h = np.array([d["high"] for d in days])
    l = np.array([d["low"] for d in days])
    c = np.array([d["close"] for d in days])
    cp = np.concatenate([[np.nan], c[:-1]])
    out = {}
    for n in WINDOWS:
        hist = []
        for end in range(n + 1, n_days + 1):  # 第 0 天无前收，从索引 1 开始
            s = slice(end - n, end)
            hist.append(yang_zhang(o[s], h[s], l[s], c[s], cp[s]))
        hist = [x for x in hist if x is not None][-YEAR_DAYS:]
        cur = hist[-1] if hist else None
        gk_cur = garman_klass(o[-n:], h[-n:], l[-n:], c[-n:]) if n_days >= n else None
        q = np.percentile(hist, [0, 25, 50, 75, 100]).tolist() if hist else None
        out[f"{n}d"] = {
            "yz": cur, "gk": gk_cur, "samples": len(hist),
            "status": "ok" if len(hist) >= YEAR_DAYS else ("insufficient_sample" if hist else "unavailable"),
            "cone": None if q is None else dict(zip(("min", "p25", "median", "p75", "max"), q)),
        }
    return {"status": "ok", "days": n_days, "first_day": days[0].get("day"), "last_day": days[-1].get("day"),
            "windows": out}


def yz_percentile(days: list[dict], n: int = 15) -> dict:
    """规格 5.0 Volatility Q-Score：15 日 YZ 在 1 年历史中的分位 × 5。"""
    if len(days) < n + 2:
        return {"status": "insufficient_sample", "value": None, "samples": 0}
    o = np.array([d["open"] for d in days])
    h = np.array([d["high"] for d in days])
    l = np.array([d["low"] for d in days])
    c = np.array([d["close"] for d in days])
    cp = np.concatenate([[np.nan], c[:-1]])
    hist = [yang_zhang(o[e - n:e], h[e - n:e], l[e - n:e], c[e - n:e], cp[e - n:e]) for e in range(n + 1, len(days) + 1)]
    hist = hist[-YEAR_DAYS:]
    cur = hist[-1]
    pct = float(np.mean(np.array(hist) <= cur))
    return {"status": "ok" if len(hist) >= YEAR_DAYS else "insufficient_sample", "value": 5.0 * pct,
            "yz15": cur, "samples": len(hist)}


def vwap(bars: list[dict], time_weighted_fallback: bool = False) -> dict:
    """当日 RTH VWAP（典型价 × 量）与成交量加权标准差（§5.2 Z_VWAP 的 [工程口径]）。

    time_weighted_fallback：指数（SPX）无常规成交量时，退化为典型价的等权（时间加权）均价与标准差，
    返回 basis="time_weighted"，不让 5.1/5.3/5.4 因缺 VWAP 整体卡死。"""
    r = [b for b in rth_bars(bars) if b.get("volume")]
    if not r:
        if not time_weighted_fallback:
            return {"status": "unavailable", "vwap": None, "std": None}
        r = [b for b in rth_bars(bars) if all(b.get(k) is not None for k in ("high", "low", "close"))]
        if not r:
            return {"status": "unavailable", "vwap": None, "std": None}
        tp = np.array([(b["high"] + b["low"] + b["close"]) / 3.0 for b in r])
        vw = float(tp.mean())
        return {"status": "ok", "vwap": vw, "std": float(tp.std()), "basis": "time_weighted"}
    tp = np.array([(b["high"] + b["low"] + b["close"]) / 3.0 for b in r])
    v = np.array([float(b["volume"]) for b in r])
    vw = float(np.sum(tp * v) / np.sum(v))
    sd = float(np.sqrt(np.sum(v * (tp - vw) ** 2) / np.sum(v)))
    return {"status": "ok", "vwap": vw, "std": sd}
