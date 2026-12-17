"""0DTE 盘口微结构 Liq / Flex（任务说明 2.txt）：盘口隐波点差流动性 + 翼部曲率 + 已验证拐点信号。

只读观察（仅观察 · 非建议）。严格因果：每帧只用 ts <= 当前帧的数据。
输入帧：{"ts": 秒, "spot": float, "contracts": [{"right":"C"|"P","strike","bid","ask","bid_size"?,"ask_size"?}],
         "txns": 可选 [{"right","strike","iv","side","premium_usd"}]}
状态保留最近 5000 点 / 200 条信号，跨交易日清零。

数据源护栏（本模块的关键实证护栏）：
- size_backed：有效 L1 挂单量样本占比 >= max(2, 有效合约数 // 3) 才为 True。False 时严禁 put_liq_repel（只能 put_liq_vacuum_watch）。
- 断档：近 4 分钟帧间隔 > gap_limit 禁止触发；快于 30s 刷新 gap_limit=90s，慢于 30s 自适应 max(90, 2.5×中位刷新间隔) 并标 low_freq_sampling。
- 尾盘：距收盘 < 45s 全部静默。
"""
from __future__ import annotations

import math
import statistics
from collections import deque
from datetime import datetime, time

from app.timeutil import ET

SAMPLE_S = 5
MAX_POINTS, MAX_SIGNALS = 5000, 200
SILENT_S = 45
GAP_S_FAST = 90.0
LOW_FREQ_THRESHOLD_S = 30.0
YEAR_S = 365 * 86400.0
TXN_PENDING_S = 60.0
SIGNAL_META = {   # name: (direction, cooldown_s, priority)
    "late_rich_calls_top": ("BEAR", 600, "high"),
    "late_put_flex_overtake_bear": ("BEAR", 240, "high"),
    "vol_crush_turn_confirm": ("BULL", 600, "normal"),
    "late_put_exhaustion_bull": ("BULL", 300, "normal"),
    "rich_puts_floor_accum_bull": ("BULL", 1800, "high"),
    "spot_up_vol_up_resid": ("BEAR", 600, "normal"),
    "call_liq_repel": ("BEAR", 600, "normal"),
    "put_liq_repel": ("BULL", 600, "normal"),
    "put_liq_vacuum_watch": ("WATCH", 600, "watch"),
    "mm_skew_reprice_bear": ("BEAR", 600, "normal"),
    "mm_skew_reprice_bull": ("BULL", 600, "normal"),
    "txn_call_exhaustion": ("BEAR", 600, "normal"),
    "txn_put_exhaustion": ("BULL", 600, "normal"),
}
DIRECTIONAL = ("late_rich_calls_top", "late_put_flex_overtake_bear", "vol_crush_turn_confirm",
               "late_put_exhaustion_bull", "rich_puts_floor_accum_bull", "spot_up_vol_up_resid")
LABELS = {"late_rich_calls_top": "◆Call贵", "late_put_flex_overtake_bear": "◆Put翼反超", "vol_crush_turn_confirm": "◆波动率回落",
          "late_put_exhaustion_bull": "★Put空竭", "rich_puts_floor_accum_bull": "◆Put托底", "spot_up_vol_up_resid": "◆价波同涨",
          "call_liq_repel": "◆Call撤单", "put_liq_repel": "◆Put撤单", "put_liq_vacuum_watch": "◇Put真空",
          "mm_skew_reprice_bear": "◆Call重定价", "mm_skew_reprice_bull": "◆Put重定价",
          "txn_call_exhaustion": "C▼Calls竭", "txn_put_exhaustion": "P▲Puts竭"}


# ---------------- 数学 ----------------
def _ncdf(x: float) -> float:
    return 0.5 * math.erfc(-x / math.sqrt(2.0))


def _npdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def _b76(F: float, K: float, sig: float, sqt: float, call: bool):
    """Forward BS（无贴现）→ (price, delta, vega)。"""
    v = sig * sqt
    d1 = (math.log(F / K) + 0.5 * v * v) / v
    d2 = d1 - v
    price = F * _ncdf(d1) - K * _ncdf(d2) if call else K * _ncdf(-d2) - F * _ncdf(-d1)
    return price, (_ncdf(d1) if call else _ncdf(d1) - 1.0), F * _npdf(d1) * sqt


def solve_iv(price: float, F: float, K: float, sqt: float, call: bool, steps: int = 8):
    """8 步带区间保护的 Newton。返回 (iv, delta, vega)，失败 None。"""
    if price <= 0 or sqt <= 0:
        return None
    lo, hi, sig = 0.01, 5.0, 0.3
    for _ in range(steps):
        p, _d, vega = _b76(F, K, sig, sqt, call)
        if p > price:
            hi = min(hi, sig)
        else:
            lo = max(lo, sig)
        if vega < 1e-9:
            sig = 0.5 * (lo + hi)
            continue
        nxt = sig - (p - price) / vega
        sig = nxt if lo < nxt < hi else 0.5 * (lo + hi)
    p, d, vega = _b76(F, K, sig, sqt, call)
    if not (0.01 <= sig <= 5.0) or abs(p - price) > max(0.02 * price, 0.05):
        return None
    return sig, d, vega


def secs_to_close(ts: float) -> float:
    d = datetime.fromtimestamp(ts, ET)
    return (datetime.combine(d.date(), time(16, 0), ET) - d).total_seconds()


def mins_since_open(ts: float) -> float:
    d = datetime.fromtimestamp(ts, ET)
    return (d - datetime.combine(d.date(), time(9, 30), ET)).total_seconds() / 60.0


def _interp_iv(pts, target: float):
    """pts = [(|delta|, iv)]；线性插值到 target，不外推。"""
    pts = sorted(pts)
    for (d0, v0), (d1, v1) in zip(pts, pts[1:]):
        if d0 <= target <= d1 and d1 > d0:
            return v0 + (v1 - v0) * (target - d0) / (d1 - d0)
    return None


def parity_forward(contracts, spot):
    """F = median(K + C_mid − P_mid)；开盘未同步守卫。返回 (F, ok, detail)。"""
    band = max(2.5, spot * 0.025) if spot < 1000 else 25.0
    by_k: dict[float, dict] = {}
    for c in contracts:
        b, a = c.get("bid"), c.get("ask")
        if b is None or a is None or not (b > 0 and a >= b and a - b <= 25 and (a + b) / 2 >= 0.10):
            continue
        if abs(c["strike"] - spot) <= band:
            by_k.setdefault(float(c["strike"]), {})[c["right"]] = (a + b) / 2
    fs = [k + d["C"] - d["P"] for k, d in by_k.items() if "C" in d and "P" in d]
    if not fs:
        return None, False, "无有效 C/P 配对"
    F = statistics.median(fs)
    if len(fs) >= 2 and abs(F - spot) > max(25.0, spot * 0.01):
        return F, False, "盘口与Spot未同步"
    return F, True, None


def compute_frame(frame: dict) -> dict:
    """单帧 → 指标。available=False 时不产生指标。"""
    ts, spot = frame["ts"], float(frame["spot"])
    out = {"ts": ts, "spot": spot, "available": False}
    cons = frame.get("contracts") or []
    F, ok, detail = parity_forward(cons, spot)
    if not ok:
        out["detail"] = detail
        return out
    tau = max(15.0, secs_to_close(ts))
    sqt = math.sqrt(tau / YEAR_S)
    rows = []
    for c in cons:
        b, a, K = c.get("bid"), c.get("ask"), float(c["strike"])
        if b is None or a is None or K <= 0:
            continue
        call = c["right"] == "C"
        mid = (a + b) / 2
        r = solve_iv(mid, F, K, sqt, call) if b > 0 and a >= b else None
        rows.append({"call": call, "K": K, "bid": b, "ask": a, "mid": mid, "iv_d": r,
                     "bsz": c.get("bid_size"), "asz": c.get("ask_size")})
    solved = [r for r in rows if r["iv_d"]]
    if len(solved) < 6:
        out["detail"] = "有效 IV 合约不足"
        return out
    near = sorted(solved, key=lambda r: abs(abs(r["iv_d"][1]) - 0.5))[:4]
    atm_iv = statistics.median(r["iv_d"][0] for r in near)
    good = [r for r in solved if 0.25 * atm_iv <= r["iv_d"][0] <= max(2.0, 3.0 * atm_iv)
            and abs(r["K"] - F) <= max(40.0, 4.5 * F * atm_iv * sqt)]
    otm = [r for r in good if 0.08 <= abs(r["iv_d"][1]) <= 0.48 and ((r["K"] > F) if r["call"] else (r["K"] < F))]
    sized = [r for r in otm if r["bsz"] is not None and r["asz"] is not None]
    size_backed = len(sized) >= max(2, len(otm) // 3)

    def liq(r):
        spread = (r["ask"] - r["bid"]) / (r["iv_d"][2] / 100.0)
        if not size_backed:
            return min(60.0, spread)
        bs, as_ = (r["bsz"] if r["bsz"] is not None else 10.0), (r["asz"] if r["asz"] is not None else 10.0)
        avg = max((bs + as_) / 2.0, 0.0)
        return min(60.0, spread / (math.sqrt(avg) + 0.5))
    side_liq = {}
    for call in (True, False):
        vals = [liq(r) for r in otm if r["call"] == call]
        # 单边撤空：ask>=0.50 且 bid<=0 → missing_pulls，每侧最多 3 个惩罚项
        pulls = [r for r in rows if r["call"] == call and r["ask"] >= 0.50 and r["bid"] <= 0 and ((r["K"] > F) == call)][:3]
        mx = max(vals) if vals else 0.0
        if pulls:   # 惩罚项：min(60, max(1.5×最大值, 4×√(τ/整日))) ——整日 = 6.5h 交易秒数（口径推断，规格未给 T）
            pen = min(60.0, max(mx * 1.5, 4.0 * math.sqrt(tau / (6.5 * 3600.0))))
            vals += [pen] * len(pulls)
        side_liq[call] = (sum(vals) / len(vals)) if vals else None
    zero_size = sum(1 for r in sized if r["bsz"] == 0 or r["asz"] == 0)
    cpts = [(abs(r["iv_d"][1]), r["iv_d"][0]) for r in good if r["call"] and r["K"] >= F * 0.98]
    ppts = [(abs(r["iv_d"][1]), r["iv_d"][0]) for r in good if not r["call"] and r["K"] <= F * 1.02]
    iv15c, iv15p = _interp_iv(cpts, 0.15), _interp_iv(ppts, 0.15)
    iv25c, iv25p = _interp_iv(cpts, 0.25), _interp_iv(ppts, 0.25)
    clip = lambda x: None if x is None else min(15.0, max(0.2, x / atm_iv))  # noqa: E731
    out.update({"available": True, "F": F, "tau_s": tau, "atm_iv": atm_iv, "size_backed": size_backed,
                "otm_call_liq": side_liq[True], "otm_put_liq": side_liq[False], "zero_size_quotes": zero_size,
                "call_flex_15d": clip(iv15c), "put_flex_15d": clip(iv15p),
                "rr25": None if iv25c is None or iv25p is None else (iv25c - iv25p) / atm_iv,
                "bfly25": None if iv25c is None or iv25p is None else (0.5 * (iv25c + iv25p) - atm_iv) / atm_iv})
    if out["call_flex_15d"] and out["put_flex_15d"]:
        out["bs_cp"] = out["call_flex_15d"] / out["put_flex_15d"]
    if out["otm_call_liq"] is not None and out["otm_put_liq"] is not None:
        out["otm_cp_liq_ratio"] = out["otm_call_liq"] / max(out["otm_put_liq"], 0.05)
    # Txn Flex（可选）：距现价 >= 5pt 的 OTM 成交，优先主动买、剔除主动卖、优先 premium >= $10k
    quote_iv = {(r["call"], r["K"]): r["iv_d"][0] for r in solved}
    for right, call in (("C", True), ("P", False)):
        cand = []
        for t in frame.get("txns") or []:
            if t.get("right") != right or not t.get("iv") or abs(float(t["strike"]) - spot) < 5 or t.get("side") in ("bid", "at_bid"):
                continue
            qv = quote_iv.get((call, float(t["strike"])))
            if qv is None:
                continue
            cand.append((float(t["iv"]), qv, float(t.get("premium_usd") or 0)))
        big = [c for c in cand if c[2] >= 10_000] or cand
        if big:
            iv, qv, prem = max(big, key=lambda c: (c[0] - c[1]) / atm_iv + 0.25 * c[0] / atm_iv)
            out["txn_call" if call else "txn_put"] = {"txn_flex": iv / atm_iv, "iv_excess": iv - qv, "premium_usd": prem}
    return out


class LiqFlexEngine:
    def __init__(self, ticker: str = "SPX"):
        self.ticker = ticker
        self.day = None
        self.reset()

    def reset(self):
        self.points: deque = deque(maxlen=MAX_POINTS)
        self.signals: deque = deque(maxlen=MAX_SIGNALS)
        self._armed: dict[str, bool] = {k: True for k in SIGNAL_META}
        self._last: dict[str, float] = {}
        self._ema = None
        self._buckets: dict[int, tuple] = {}
        self._intervals: deque = deque(maxlen=40)
        self._last_ts = None
        self._pending: list[dict] = []
        self.latest: dict = {}                                     # 尚未收到行情：空字典（读取方一律按缺省处理）

    # ---- 公共 ----
    @property
    def ps(self) -> float:
        s = self.points[-1]["spot"] if self.points else 7000.0
        return 1.0 if self.ticker.upper() in ("SPX", "SPXW") else min(1.0, max(0.01, s / 7000.0))

    def gap_limit(self) -> float:
        med = statistics.median(self._intervals) if self._intervals else SAMPLE_S
        return GAP_S_FAST if med <= LOW_FREQ_THRESHOLD_S else max(GAP_S_FAST, 2.5 * med)

    def low_freq(self) -> bool:
        return bool(self._intervals) and statistics.median(self._intervals) > LOW_FREQ_THRESHOLD_S

    def _hist(self, t: float, back: float, key: str = None):
        """严格因果：最近一个 ts <= t − back 的点（key 缺省返回点本身）。"""
        for p in reversed(self.points):
            if p["ts"] <= t - back:
                return p if key is None else p.get(key)
        return None

    def _window(self, t: float, secs: float):
        return [p for p in self.points if t - secs <= p["ts"] <= t]

    # ---- 喂帧 ----
    def feed(self, frame: dict) -> list[dict]:
        ts = float(frame["ts"])
        day = datetime.fromtimestamp(ts, ET).date()
        if self.day != day:
            self.day = day
            self.reset()
        if self._last_ts is not None and ts <= self._last_ts:
            return []
        if self._last_ts is not None:
            self._intervals.append(ts - self._last_ts)
        self._last_ts = ts
        m = compute_frame(frame)
        if not m["available"]:
            self.latest = m
            return []
        self._derive(m)
        self.points.append(m)
        self.latest = m
        return self._signals(m)

    def _derive(self, m: dict) -> None:
        ts = m["ts"]
        for side, key in (("call", "otm_call_liq"), ("put", "otm_put_liq")):
            hist = [p[key] for p in self._window(ts, 300) if p.get(key) is not None]
            base = statistics.median(hist) if len(hist) >= 6 and m.get(key) is not None else None
            m[f"{side}_liq_surge"] = (m[key] / max(base, 1e-9)) if base else None
        cs, ps_ = m["call_liq_surge"], m["put_liq_surge"]
        m["liq_asym"] = cs / max(ps_, 0.2) if cs is not None and ps_ is not None else None
        m["is_bilateral_shock"] = bool(cs is not None and ps_ is not None and min(cs, ps_) >= 2.0
                                       and max(cs / ps_, ps_ / cs) < 1.35) if cs and ps_ else False
        if m.get("bs_cp") is not None:
            if self._ema is None:
                self._ema = m["bs_cp"]
            else:
                dt = max(ts - self.points[-1]["ts"], 1.0) if self.points else SAMPLE_S
                a = 1 - math.exp(-dt / 18.0)
                self._ema += a * (m["bs_cp"] - self._ema)
            m["bs_cp_ema"] = self._ema
            b = int(ts // 30)
            self._buckets[b] = (ts, self._ema)
            win = [v for k, (t0, v) in self._buckets.items() if ts - 3600 <= t0 <= ts and k != b]
            if len(win) >= 8:
                base = statistics.median(win)
                sd = max(statistics.pstdev(win), 0.015)
                m["bs_cp_base60"], m["bs_cp_exc"] = base, self._ema - base
                m["bs_cp_z60"] = (self._ema - base) / sd
        self._residuals(m)

    def _residuals(self, m: dict) -> None:
        """30s 分桶 + 3 分钟变动的因果 OLS（只用严格早于当前桶的数据）。"""
        ts, cur_b = m["ts"], int(m["ts"] // 30)
        seen: dict[int, dict] = {}
        for p in self.points:
            if ts - 3600 <= p["ts"] and int(p["ts"] // 30) < cur_b:
                seen[int(p["ts"] // 30)] = p
        xs, ya, yr = [], [], []
        for b, p in seen.items():
            q = seen.get(b - 6)
            if q and p.get("atm_iv") and q.get("atm_iv") and p.get("rr25") is not None and q.get("rr25") is not None:
                xs.append(p["spot"] - q["spot"])
                ya.append(p["atm_iv"] - q["atm_iv"])
                yr.append(p["rr25"] - q["rr25"])
        ref = self._hist(ts, 180)
        if len(xs) < 20 or ref is None or ref.get("rr25") is None or m.get("rr25") is None:
            return

        def fit(x, y, lo=None, hi=None):
            mx, my = statistics.fmean(x), statistics.fmean(y)
            sxx = sum((a - mx) ** 2 for a in x)
            slope = sum((a - mx) * (b - my) for a, b in zip(x, y)) / sxx if sxx > 0 else 0.0
            if lo is not None:
                slope = min(hi, max(lo, slope))
            icpt = my - slope * mx
            res = [b - (icpt + slope * a) for a, b in zip(x, y)]
            return slope, icpt, statistics.pstdev(res)
        dx = m["spot"] - ref["spot"]
        sa, ia, sda = fit(xs, ya, -0.02, 0.0)
        sr, ir, sdr = fit(xs, yr)
        m["res_atm_z"] = ((m["atm_iv"] - ref["atm_iv"]) - (ia + sa * dx)) / max(sda, 0.004)
        m["res_rr25_z"] = ((m["rr25"] - ref["rr25"]) - (ir + sr * dx)) / max(sdr, 0.008)

    # ---- 信号 ----
    def _ctx(self, m: dict) -> dict:
        t, ps = m["ts"], self.ps
        w30 = self._window(t, 1800)
        sp = [p["spot"] for p in w30]
        lo, hi = min(sp), max(sp)
        rng = hi - lo
        ago = lambda s: (self._hist(t, s, "spot"))  # noqa: E731
        ret = lambda s: None if ago(s) is None else m["spot"] - ago(s)  # noqa: E731
        return {"ps": ps, "rng30": rng, "pos30": (m["spot"] - lo) / rng if rng > 0 else 0.5, "lo30": lo, "hi30": hi,
                "ret1": ret(60), "ret5": ret(300), "ret15": ret(900), "tail": secs_to_close(t) <= 35 * 60,
                "stc": secs_to_close(t), "since_open": mins_since_open(t)}

    def _gap_ok(self, t: float) -> bool:
        pts = self._window(t, 240)
        if len(pts) < 2:
            return False
        gaps = [b["ts"] - a["ts"] for a, b in zip(pts, pts[1:])] + [t - pts[-1]["ts"], pts[0]["ts"] - (t - 240)]
        return max(gaps) <= self.gap_limit()

    def _signals(self, m: dict) -> list[dict]:
        t = m["ts"]
        if secs_to_close(t) < SILENT_S or secs_to_close(t) < 0:
            return []
        if len(self.points) < 12:
            return []
        c = self._ctx(m)
        ps, bil = c["ps"], m.get("is_bilateral_shock")
        z, exc = m.get("bs_cp_z60"), m.get("bs_cp_exc")
        pf, cf = m.get("put_flex_15d"), m.get("call_flex_15d")
        fired = []

        def fire(name, cond, reset=False, extra=None):
            if reset:
                self._armed[name] = True
            if not cond or not self._armed[name] or not self._gap_ok(t):
                return
            if t - self._last.get(name, -1e18) < SIGNAL_META[name][1]:
                return
            self._armed[name] = False
            self._last[name] = t
            d, cd, pr = SIGNAL_META[name]
            sig = {"name": name, "label": LABELS[name], "direction": d, "priority": pr, "ts": t, "spot": m["spot"],
                   "size_backed": m["size_backed"], "low_freq_sampling": self.low_freq(), "bs_cp_z60": z,
                   "safety": "仅观察 · 非建议", **(extra or {})}
            self.signals.append(sig)
            fired.append(sig)

        # 1
        if z is not None and c["ret15"] is not None and c["ret5"] is not None:
            fire("late_rich_calls_top", c["tail"] and not bil and c["ret15"] >= 6 * ps and c["ret5"] >= 0 and z >= 1.5 and exc >= 0.02,
                 reset=(z < 0.8 or exc < 0.005))
        # 2
        w3 = self._window(t, 180)
        p1m = self._hist(t, 60)
        if pf and cf and p1m and p1m.get("put_flex_15d") and len(w3) >= 3 and c["ret15"] is not None:
            now_over = pf > cf + 0.010
            prev_over = p1m["put_flex_15d"] > p1m["call_flex_15d"] + 0.010
            pmin = min(p["put_flex_15d"] for p in w3 if p.get("put_flex_15d"))
            cmax = max(p["call_flex_15d"] for p in w3 if p.get("call_flex_15d"))
            fire("late_put_flex_overtake_bear",
                 c["tail"] and not bil and c["pos30"] >= 0.65 and c["rng30"] >= 8 * ps and c["ret15"] >= 4 * ps
                 and now_over and not prev_over and pf - pmin >= 0.030 and cmax - cf >= 0.015, reset=not now_over)
        # 3
        w4 = self._window(t, 240)
        if p1m and c["ret1"] is not None and len(w4) >= 6 and m.get("res_rr25_z") is not None and p1m.get("rr25") is not None:
            p3 = self._hist(t, 180)
            drop3 = (p1m["spot"] - p3["spot"]) if p3 else 0.0
            iv3 = p3["atm_iv"] if p3 else None
            pk = max(p["atm_iv"] for p in self._window(t, 180))
            cond = (c["pos30"] <= 0.25 and c["rng30"] >= 8 * ps and drop3 <= -4 * ps and c["ret1"] >= 0.5 * ps
                    and iv3 and pk / iv3 - 1 >= 0.03 and m["atm_iv"] / p1m["atm_iv"] - 1 <= -0.02
                    and m["rr25"] - p1m["rr25"] >= 0.015 and m["res_rr25_z"] >= 0.5)
            fire("vol_crush_turn_confirm", bool(cond), reset=c["pos30"] > 0.5)
        # 4
        w10 = [p for p in self._window(t, 600) if p.get("bs_cp_z60") is not None]
        w10f = [p for p in self._window(t, 600) if p.get("put_flex_15d")]
        if z is not None and w10 and w10f and m.get("res_rr25_z") is not None and c["ret15"] is not None and c["ret1"] is not None:
            low = min(w10, key=lambda p: p["bs_cp_z60"])
            was = low["bs_cp_z60"] <= -1.5 and low["bs_cp_exc"] <= -0.025
            pk_pf = max(p["put_flex_15d"] for p in w10f)
            fire("late_put_exhaustion_bull",
                 c["tail"] and not bil and c["pos30"] <= 0.25 and c["rng30"] >= 10 * ps and c["ret15"] <= -6 * ps and was
                 and z - low["bs_cp_z60"] >= 0.8 and pk_pf - pf >= 0.008 and m["res_rr25_z"] >= 1.0 and c["ret1"] >= 0.3 * ps,
                 reset=z > -0.5)
        # 5
        w30 = self._window(t, 1800)
        if c["since_open"] >= 20 and c["stc"] >= 45 * 60 and len(w30) >= 20:
            rich = sum(1 for p in w30 if (p.get("put_flex_15d") or 0) >= 1.12 and (p.get("call_flex_15d") or 9) <= 1.00) / len(w30)
            zone = [p["ts"] for p in w30 if p["spot"] - c["lo30"] <= 6 * ps]
            span = (zone[-1] - zone[0]) / 60 if zone else 0
            p3 = self._hist(t, 180)
            iv20 = max((p["atm_iv"] for p in self._window(t, 1200)), default=None)
            cond = (rich >= 0.75 and span >= 8 and c["rng30"] >= 10 * ps and 3 * ps <= m["spot"] - c["lo30"] <= 14 * ps
                    and p3 is not None and m["spot"] - p3["spot"] >= 3 * ps and iv20 and m["atm_iv"] / iv20 - 1 <= -0.05)
            fire("rich_puts_floor_accum_bull", bool(cond), reset=rich < 0.5)
        # 6
        if (c["since_open"] >= 15 and c["stc"] > 25 * 60 and z is not None and p1m and m.get("res_atm_z") is not None
                and m.get("res_rr25_z") is not None):
            p4 = self._hist(t, 240)
            surge3 = (p1m["spot"] - p4["spot"]) if p4 else 0.0
            fire("spot_up_vol_up_resid", z >= 0 and c["pos30"] >= 0.75 and c["rng30"] >= 8 * ps and surge3 >= 4 * ps
                 and c["ret1"] is not None and c["ret1"] <= -0.3 * ps and m["res_atm_z"] >= 1.2 and m["res_rr25_z"] <= -0.8,
                 reset=c["pos30"] < 0.5)
        # 7 撤单排斥 vs 流动性真空
        cs, psg, asym = m.get("call_liq_surge"), m.get("put_liq_surge"), m.get("liq_asym")
        if cs is not None and psg is not None and asym is not None and not bil:
            ratio_cp = m.get("otm_cp_liq_ratio") or 0.0
            pc = (1.0 / ratio_cp) if ratio_cp > 0 else 0.0           # put/call 点差比
            if m["size_backed"]:
                fire("call_liq_repel", cs >= 1.55 and asym >= 1.35 and ratio_cp >= 1.35, reset=cs < 1.2)
                fire("put_liq_repel", psg >= 1.55 and (1.0 / max(asym, 1e-9)) >= 1.35 and pc >= 1.35, reset=psg < 1.2)
            else:   # 严禁 put_liq_repel：纯点差 Put 暴涨 = 下行流动性真空，不是支撑
                fire("put_liq_vacuum_watch", psg >= 1.85 and (1.0 / max(asym, 1e-9)) >= 1.65 and pc >= 1.65, reset=psg < 1.3,
                     extra={"hint": "下行流动性真空，慎接飞刀"})
        # 8
        self._txn_branches(m, fire, z)
        return fired

    def _txn_branches(self, m: dict, fire, z) -> None:
        """第 8 条：OTM 主动买尖峰 → 60 秒内二分支确认。
        (a) 同侧 bs_flex 抬升 >= max(0.06, 5%) 或对侧流动性抽离 >= 1.20x → mm_skew_reprice_bear/bull；
        (b) 60 秒到期仍未重定价，且处于极值区、ATM IV 回落 <= -2% → txn_call/put_exhaustion。"""
        t = m["ts"]
        for side, key in (("call", "txn_call"), ("put", "txn_put")):
            tx = m.get(key)
            if not tx or tx["premium_usd"] < 20_000 or tx["iv_excess"] < 0.03:
                continue
            hist = [p[key]["txn_flex"] for p in self._window(t, 900) if p.get(key)]
            base = max(1.85, 1.45 * statistics.median(hist)) if len(hist) >= 3 else 1.85
            if tx["txn_flex"] >= base and not any(q["side"] == side and t - q["ts"] < TXN_PENDING_S for q in self._pending):
                self._pending.append({"side": side, "ts": t, "atm_iv": m["atm_iv"],
                                      "flex": m.get("call_flex_15d" if side == "call" else "put_flex_15d"),
                                      "opp_liq": m.get("otm_put_liq" if side == "call" else "otm_call_liq"), "done": False})
        keep = []
        for q in self._pending:
            age = t - q["ts"]
            if age > TXN_PENDING_S + SAMPLE_S:
                continue
            flex_now = m.get("call_flex_15d" if q["side"] == "call" else "put_flex_15d")
            opp_now = m.get("otm_put_liq" if q["side"] == "call" else "otm_call_liq")
            repriced = bool(q["flex"] and flex_now and flex_now - q["flex"] >= max(0.06, 0.05 * q["flex"])) or bool(
                q["opp_liq"] and opp_now and opp_now / max(q["opp_liq"], 1e-9) >= 1.20)
            if repriced and not q["done"]:
                fire("mm_skew_reprice_bear" if q["side"] == "call" else "mm_skew_reprice_bull", True, extra={"spike_ts": q["ts"]})
                q["done"] = True
            elif age >= TXN_PENDING_S and not q["done"]:
                extreme = z is not None and ((q["side"] == "call" and z >= 1.5) or (q["side"] == "put" and z <= -1.5))
                if extreme and m["atm_iv"] / q["atm_iv"] - 1 <= -0.02:
                    fire("txn_call_exhaustion" if q["side"] == "call" else "txn_put_exhaustion", True, extra={"spike_ts": q["ts"]})
                q["done"] = True
            if not q["done"]:
                keep.append(q)
        self._pending = keep

    # ---- 对外 ----
    def snapshot(self) -> dict:
        m = getattr(self, "latest", None) or {}
        return {"ticker": self.ticker, "safety": "仅观察 · 非建议", "latest": m, "low_freq_sampling": self.low_freq(),
                "gap_limit_s": self.gap_limit(), "signals": list(self.signals)[-50:], "points": len(self.points)}


def evaluate_microstructure_resonance(engine: "LiqFlexEngine | dict", at_utc: float, market_side: str) -> dict:
    """过去 600s 内 6 类方向性信号与 market_side（'up'|'down'）的共振：aligned / opposed / neutral。"""
    sigs = list(engine.signals) if isinstance(engine, LiqFlexEngine) else list(engine.get("signals", []))
    latest = (engine.latest if isinstance(engine, LiqFlexEngine) else engine.get("latest")) or {}
    want = "BULL" if market_side == "up" else "BEAR"
    recent = [s for s in sigs if s["name"] in DIRECTIONAL and at_utc - 600 <= s["ts"] <= at_utc]
    same = any(s["direction"] == want for s in recent)
    opp = any(s["direction"] not in (want, "WATCH") for s in recent)
    z = latest.get("bs_cp_z60")
    return {"alignment": "opposed" if opp else "aligned" if same else "neutral",
            "flex_crowded": bool(z is not None and ((market_side == "up" and z >= 1.5) or (market_side == "down" and z <= -1.5))),
            "iv_crush_tailwind": any(s["name"] == "vol_crush_turn_confirm" for s in recent)}


def frame_from_chain(chain, spot: float, now: datetime, expiry=None, ts: float | None = None) -> dict:
    """Chain（engine.exposures.Chain）→ Liq/Flex 帧：只取当日（或指定）到期合约。"""
    exp = expiry or now.astimezone(ET).date()
    cons = []
    for i in range(len(chain)):
        if chain.expiry[i] != exp:
            continue
        cons.append({"right": "C" if chain.is_call[i] else "P", "strike": float(chain.strike[i]),
                     "bid": None if chain.bid[i] != chain.bid[i] else float(chain.bid[i]),
                     "ask": None if chain.ask[i] != chain.ask[i] else float(chain.ask[i]),
                     "bid_size": None if chain.bid_sz is None or chain.bid_sz[i] != chain.bid_sz[i] else float(chain.bid_sz[i]),
                     "ask_size": None if chain.ask_sz is None or chain.ask_sz[i] != chain.ask_sz[i] else float(chain.ask_sz[i])})
    return {"ts": ts if ts is not None else now.timestamp(), "spot": float(spot), "contracts": cons}


def chain_size_backed(chain, expiry=None, now: datetime | None = None) -> dict:
    """数据源护栏：本地链快照是否带真实 L1 bid/ask size；供 /api 与前端标注。"""
    if chain is None or chain.bid_sz is None or chain.ask_sz is None:
        return {"size_backed": False, "valid_size": 0, "valid_quotes": 0, "reason": "链快照无 L1 挂单量字段"}
    n = valid = 0
    for i in range(len(chain)):
        if expiry is not None and chain.expiry[i] != expiry:
            continue
        b, a = chain.bid[i], chain.ask[i]
        if b == b and a == a and b > 0 and a >= b:
            n += 1
            if chain.bid_sz[i] == chain.bid_sz[i] and chain.ask_sz[i] == chain.ask_sz[i]:
                valid += 1
    ok = valid >= max(2, n // 3)
    return {"size_backed": bool(ok), "valid_size": valid, "valid_quotes": n,
            "reason": None if ok else "有效挂单量样本占比不足 max(2, 有效合约数//3)"}
