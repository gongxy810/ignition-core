"""规格 2.3：做市商对冲冲击（HIRO）与净权利金流（Market Tide）的分钟累计簿、滚动窗、篮子与量程表（纯计算）。

原文：docs/specs/source/options-signal-spec.md 规格 2.3（图 208、195、183、196、192、280、168、170）。
- contribution() 是原文 RealTimeOrderflowAggregator.update 的逐笔版本（补防护）；逐笔源带条件码时用它。
- 当前数据源由 engine/orderflow.py 的 OrderflowEngine 逐笔算好同一公式的贡献，本模块只按分钟累计（apply_engine），
  两条路径对同一输入结果相同（tests/test_flow_panel.py 有对照），HIRO / Tide 口径只有一份。
"""
from __future__ import annotations

import math
from bisect import bisect_right
from datetime import datetime

from app.timeutil import ET, wall

TIDE_EXEMPT = frozenset({"u", "v"})
REPORT_CONDS = frozenset("ABCDEFGH")     # 撤单 / 乱序延迟报告：0.1 条件码表规定不进方向推断，两条曲线都不计
HIRO_EXEMPT = REPORT_CONDS | frozenset("cdhknopqrsuv")
TIDE_CAP_USD = 2_000_000.0
OTM_DELTA = 0.50
WINDOWS_MIN = (5, 15, 60)
FIELDS = ("call_sh", "put_sh", "call_usd", "put_usd", "dte0_sh", "dte0_usd",
          "ncp", "npp", "ncp_otm", "npp_otm", "dw", "dw_otm")
SHARE_FIELDS = ("call_sh", "put_sh", "dte0_sh")
IDX = {k: i for i, k in enumerate(FIELDS)}
BASKETS = {"SP500": ("SPX", "SPY", "XSP")}
OPEN_MIN, CLOSE_MIN = 570, 960           # 09:30–16:00 ET
GAUGE_LONG, GAUGE_SHORT = 30, 5


def _num(x) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def contribution(*, is_call: bool, dte: int, price, size, mult, delta, spot, cond: str | None, d_strict, d_full) -> list[float]:
    """单笔成交 → FIELDS 各项增量。Δ 或现价缺失只影响用到它的项，不猜。"""
    out = [0.0] * len(FIELDS)
    q, m, px, dl, s = _num(size), _num(mult), _num(price), _num(delta), _num(spot)
    if q is None or q <= 0 or m is None or m <= 0 or cond in REPORT_CONDS:
        return out
    if cond not in HIRO_EXEMPT and d_full and dl is not None:  # 图 208：h_sh = d_full·Q·M·Δ，h_$ = h_sh·S
        sh = d_full * q * m * dl
        usd = sh * s if s is not None and s > 0 else 0.0
        out[IDX["call_sh" if is_call else "put_sh"]] = sh
        out[IDX["call_usd" if is_call else "put_usd"]] = usd
        if dte == 0:
            out[IDX["dte0_sh"]], out[IDX["dte0_usd"]] = sh, usd
    if d_strict and cond not in TIDE_EXEMPT and px is not None and px > 0:  # 图 168 / 196 / 192 / 280
        raw = px * q * m
        cap = min(raw, TIDE_CAP_USD)
        k = "ncp" if is_call else "npp"
        out[IDX[k]] = d_strict * cap
        if dl is not None:
            out[IDX["dw"]] = d_strict * raw * dl
            if abs(dl) < OTM_DELTA:
                out[IDX[f"{k}_otm"]] = d_strict * cap
                out[IDX["dw_otm"]] = out[IDX["dw"]]
    return out


def engine_contribution(c) -> list[float]:
    """OrderflowEngine 的 Contribution → FIELDS。多腿不进规格默认口径。"""
    if c is None or c.multi:
        return [0.0] * len(FIELDS)
    otm = bool(c.ncp_otm or c.npp_otm)
    return [c.sh if c.is_call else 0.0, 0.0 if c.is_call else c.sh, c.usd if c.is_call else 0.0, 0.0 if c.is_call else c.usd,
            c.sh if c.zero_dte else 0.0, c.usd if c.zero_dte else 0.0, c.ncp, c.npp, c.ncp_otm, c.npp_otm, c.dw, c.dw if otm else 0.0]


def minute_end(ts: datetime) -> int:
    return (wall(ts.astimezone(ET)) // 60 + 1) * 60


class FlowBook:
    """单标的当日分钟增量簿。写入 O(1)；累计序列在读取时生成（≤ 406 点）。"""

    __slots__ = ("by_min", "n", "last_ts")

    def __init__(self):
        self.by_min: dict[int, list[float]] = {}
        self.n = 0
        self.last_ts: float | None = None

    def add(self, minute: int, inc: list[float], sign: float = 1.0) -> None:
        b = self.by_min.get(minute)
        if b is None:
            b = self.by_min[minute] = [0.0] * len(FIELDS)
        for i, v in enumerate(inc):
            if v:
                b[i] += sign * v

    def update(self, ts: datetime, **kw) -> None:
        """带条件码的逐笔源入口（contribution 的参数）。"""
        self.add(minute_end(ts), contribution(**kw))
        self.touch(ts)

    def touch(self, ts: datetime) -> None:
        self.n += 1
        t = ts.timestamp()
        self.last_ts = t if self.last_ts is None or t > self.last_ts else self.last_ts

    def apply_engine(self, old, new) -> None:
        """同一 uid 的旧贡献撤销、新贡献计入。"""
        if old is not None:
            self.add(old.ts_min, engine_contribution(old), -1.0)
        if new is not None:
            self.add(new.ts_min, engine_contribution(new))

    def columns(self) -> dict:
        """{time: [...], 各字段累计: [...]}。"""
        ts = sorted(self.by_min)
        out: dict = {"time": ts, **{k: [] for k in FIELDS}}
        cum = [0.0] * len(FIELDS)
        for m in ts:
            for i, v in enumerate(self.by_min[m]):
                cum[i] += v
                out[FIELDS[i]].append(round(cum[i], 2))
        return out


def from_flow_snapshot(snap: dict | None) -> dict | None:
    """已有回放快照（/api/flow 同一引擎的分钟序列）→ 累计列。分项股数与 Δ 加权没有存，记 None，等后台补算。"""
    ser = (snap or {}).get("series") or []
    if not ser:
        return None
    ohlc = {r["time"]: r for r in ((snap.get("hiro_ohlc") or {}).get("single:any") or [])}
    out: dict = {"time": [r["time"] for r in ser], **{k: None for k in FIELDS}}
    for dst, src in (("dte0_usd", "hiro_0dte_usd"), ("ncp", "ncp"), ("npp", "npp"), ("ncp_otm", "ncp_otm"), ("npp_otm", "npp_otm")):
        out[dst] = [r.get(src) for r in ser]
    if ohlc:
        for side in ("call", "put"):
            last, col = 0.0, []
            for r in ser:
                last = ((ohlc.get(r["time"]) or {}).get(side) or {}).get("c", last)
                col.append(last)
            out[f"{side}_usd"] = col
    return out


def combine(cols: list[dict]) -> dict | None:
    """跨标的按美元求和（图 183）：时间轴取并集，各自累计值向前沿用。不同标的的股数不可相加 → None。"""
    cols = [c for c in cols if c and c["time"]]
    if not cols:
        return None
    ts = sorted(set().union(*[c["time"] for c in cols]))
    out: dict = {"time": ts}
    for k in FIELDS:
        if (k in SHARE_FIELDS and len(cols) > 1) or any(c[k] is None for c in cols):
            out[k] = None
            continue
        tot = [0.0] * len(ts)
        for c in cols:
            j, last, ct, cv = 0, 0.0, c["time"], c[k]
            for i, t in enumerate(ts):
                while j < len(ct) and ct[j] <= t:
                    last = cv[j]
                    j += 1
                tot[i] += last
        out[k] = [round(v, 2) for v in tot]
    return out


def rolling(times: list[int], cum: list[float] | None, minutes: int) -> list[float] | None:
    """图 195：X_W(t) = X(t) − X(t − W)；t − W 早于首个采样点时基数为 0。"""
    if cum is None:
        return None
    out = []
    for i, t in enumerate(times):
        j = bisect_right(times, t - minutes * 60, 0, i + 1) - 1
        out.append(round(cum[i] - (cum[j] if j >= 0 else 0.0), 2))
    return out


def _sum(a, b, sign: float = 1.0):
    return None if a is None or b is None else [round(x + sign * y, 2) for x, y in zip(a, b)]


def panel_series(cols: dict, *, window: int = 0, otm_only: bool = False) -> dict:
    """累计列 → 面板三层所需序列。window = 0 为日内累计，否则为滚动窗口值。"""
    sfx = "_otm" if otm_only else ""
    s = {"call_usd": cols["call_usd"], "put_usd": cols["put_usd"], "total_usd": _sum(cols["call_usd"], cols["put_usd"]),
         "call_sh": cols["call_sh"], "put_sh": cols["put_sh"], "total_sh": _sum(cols["call_sh"], cols["put_sh"]),
         "dte0_usd": cols["dte0_usd"], "dte0_sh": cols["dte0_sh"],
         "ncp": cols[f"ncp{sfx}"], "npp": cols[f"npp{sfx}"], "net": _sum(cols[f"ncp{sfx}"], cols[f"npp{sfx}"], -1.0), "dw": cols[f"dw{sfx}"]}
    if window:
        s = {k: rolling(cols["time"], v, window) for k, v in s.items()}
    return {"time": cols["time"], **s}


def minute_of_day(wall_s: int) -> int:
    return (wall_s % 86400) // 60


def day_range(cols: dict | None) -> dict | None:
    """一个交易日 09:30–16:00 内 HIRO 累计值的极值（含开盘 0 点）。"""
    if not cols or not cols["time"]:
        return None
    keep = [i for i, t in enumerate(cols["time"]) if OPEN_MIN < minute_of_day(t) <= CLOSE_MIN]
    out = {}
    for k in ("usd", "sh"):
        tot = _sum(cols[f"call_{k}"], cols[f"put_{k}"])
        v = None if tot is None else [0.0, *(tot[i] for i in keep)]
        out[k] = [min(v), max(v)] if v and len(v) > 1 else None
    return out


def is_complete_day(counts: dict[int, int]) -> bool:
    """半小时桶笔数（桶号 = 分钟 // 30，19..31 为 09:30–16:00）：任一桶不足最大桶的 10% → 当日成交有缺口，不能当历史极值。"""
    v = [counts.get(i, 0) for i in range(OPEN_MIN // 30, CLOSE_MIN // 30)]
    return max(v) > 0 and min(v) >= 0.10 * max(v)


def gauge(current: float | None, days: list[tuple[str, list[float] | None]]) -> dict:
    """HIRO Signal Gauge：days = 当日之前的完整交易日 [(日期, [低, 高])]，旧 → 新。
    不足 5 日不给百分位（insufficient_sample）；5–29 日给百分位并标 partial。"""
    hist = [(d, r) for d, r in days if r][-GAUGE_LONG:]

    def band(n: int):
        rs = [r for _, r in hist[-n:]]
        return [min(r[0] for r in rs), max(r[1] for r in rs)] if rs else None

    def pct(b, need: int):
        if current is None or b is None or len(hist) < need or b[1] <= b[0]:
            return None
        return round(100.0 * min(1.0, max(0.0, (current - b[0]) / (b[1] - b[0]))), 1)

    lo, sh = band(GAUGE_LONG), band(GAUGE_SHORT)
    n = len(hist)
    return {"current": current, "days": n, "range_30d": lo, "range_5d": sh, "pct_30d": pct(lo, GAUGE_SHORT), "pct_5d": pct(sh, GAUGE_SHORT),
            "beyond": None if current is None or lo is None or n < GAUGE_SHORT else current > lo[1] or current < lo[0],
            "status": "insufficient_sample" if n < GAUGE_SHORT else "partial" if n < GAUGE_LONG else "ok"}
