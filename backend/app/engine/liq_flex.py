"""0DTE 盘口微结构 Liq / Flex（任务说明 2.txt）：盘口隐波点差流动性 + 翼部曲率 + 已验证拐点信号。

只读观察（仅观察 · 非建议）。严格因果：每帧只用 ts <= 当前帧的数据。
输入帧：{"ts": 秒, "spot": float, "contracts": [{"right":"C"|"P","strike","bid","ask","bid_size"?,"ask_size"?}],
         "txns": 可选 [{"right","strike","iv","side","premium_usd"}]}
状态保留最近 5000 点 / 200 条信号，跨交易日清零。

数据源护栏（本模块的关键实证护栏）：
- size_backed：有效 L1 挂单量样本占比 >= max(2, 有效合约数 // 3) 才为 True。False 时严禁 put_liq_repel（只能 put_liq_vacuum_watch）。
- 断档：近 4 分钟帧间隔 > 90s 禁止触发（硬阈值，不随采样频率放宽）；中位刷新 > 30s 标 low_freq_sampling；
  中位刷新 > 90s 时信号能力 unavailable（API 仍出数）。
- 尾盘：距实际收盘（交易日历，半日市 13:00）< 45s 全部静默。
"""
from __future__ import annotations

import bisect
import math
import statistics
from collections import deque
from datetime import date, datetime, time
from functools import lru_cache

from app.timeutil import ET

SAMPLE_S = 5
MAX_POINTS, MAX_SIGNALS = 5000, 200
SILENT_S = 45
GAP_S_FAST = 90.0
LOW_FREQ_THRESHOLD_S = 30.0
YEAR_S = 365 * 86400.0
TXN_PENDING_S = 60.0
TXN_MAX_AGE_S = 60.0          # 成交事件时点必须在 [帧时刻 − 60s, 帧时刻]
TXN_MIN_HIST = 3              # 15m 中位阈值至少 3 个历史样本（不含当前帧），否则用保底 1.85
CROWD_STALE_S = 90.0          # 共振拥挤度：最近一帧可用状态距 at_utc 超过 90s 视为失效
INDEX_TICKERS = frozenset({"SPX", "SPXW", "NDX", "NDXP", "RUT", "RUTW", "XSP", "VIX"})
MIN_RETEST_S = 60.0           # 第 5 类：两次触底之间至少离开低位区 60s 才算重测
BUY_SIDES = frozenset({"ask", "at_ask", "above_ask", "buy", "b", "aggressive_buy"})
SELL_SIDES = frozenset({"bid", "at_bid", "below_bid", "sell", "s", "aggressive_sell"})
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


IV_LO, IV_HI = 0.01, 5.0


def _fin(*xs) -> bool:
    return all(isinstance(x, (int, float)) and math.isfinite(x) for x in xs)


def solve_iv(price: float, F: float, K: float, sqt: float, call: bool, steps: int = 8):
    """8 步带区间保护的 Newton。返回 (iv, delta, vega)，失败 None。
    预检：目标价必须被 [0.01, 5.0] 两端模型价夹住（否则不可解，如低于内在价值）；达到收敛容差即停止，
    精确命中根时不再离开；拒绝非有限结果。"""
    if not _fin(price, F, K, sqt) or price <= 0 or sqt <= 0 or F <= 0 or K <= 0:
        return None
    p_lo, p_hi = _b76(F, K, IV_LO, sqt, call)[0], _b76(F, K, IV_HI, sqt, call)[0]
    tol = max(1e-6 * price, 1e-8)
    if not (p_lo - tol <= price <= p_hi + tol):
        return None
    lo, hi, sig = IV_LO, IV_HI, 0.3
    for _ in range(steps):
        p, _d, vega = _b76(F, K, sig, sqt, call)
        if abs(p - price) <= tol:
            break
        if p > price:
            hi = sig
        else:
            lo = sig
        nxt = sig - (p - price) / vega if vega > 1e-12 else math.nan
        sig = nxt if math.isfinite(nxt) and lo <= nxt <= hi else 0.5 * (lo + hi)
    p, d, vega = _b76(F, K, sig, sqt, call)
    if not _fin(sig, p, d, vega) or not (IV_LO <= sig <= IV_HI) or abs(p - price) > max(0.005 * price, 0.01):
        return None
    return sig, d, vega


@lru_cache(maxsize=1024)
def session_close(d: date) -> time:
    """实际收盘时刻（交易日历：常规 16:00，半日市 13:00）；超出日历范围按 16:00。"""
    try:
        from app.engine.clock import _calendar
        return _calendar().session_close(d.isoformat()).tz_convert(ET).time()
    except Exception:  # noqa: BLE001
        return time(16, 0)


def secs_to_close(ts: float) -> float:
    d = datetime.fromtimestamp(ts, ET)
    return (datetime.combine(d.date(), session_close(d.date()), ET) - d).total_seconds()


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


def parity_forward(contracts, spot, is_index: bool | None = None):
    """F = median(K + C_mid − P_mid)；开盘未同步守卫。返回 (F, ok, detail)。
    配对带：指数 25pt，非指数 max(2.5, spot×2.5%)——由调用方显式给出标的类型（缺省才按价格推断）。
    同 (strike, right) 重复行取价差最窄者；spot / strike / F 必须有限且为正。"""
    if not _fin(spot) or spot <= 0:
        return None, False, "现价无效"
    if is_index is None:
        is_index = spot >= 1000
    band = 25.0 if is_index else max(2.5, spot * 0.025)
    by_k: dict[float, dict] = {}
    for c in contracts:
        b, a, k = c.get("bid"), c.get("ask"), c.get("strike")
        if not _fin(b, a, k) or k <= 0 or not (b > 0 and a >= b and a - b <= 25 and (a + b) / 2 >= 0.10):
            continue
        if abs(k - spot) <= band:
            slot = by_k.setdefault(float(k), {})
            old = slot.get(c["right"])
            if old is None or (a - b) < old[1]:
                slot[c["right"]] = ((a + b) / 2, a - b)
    fs = [k + d["C"][0] - d["P"][0] for k, d in by_k.items() if "C" in d and "P" in d]
    fs = [f for f in fs if math.isfinite(f) and f > 0]
    if not fs:
        return None, False, "无有效 C/P 配对"
    F = statistics.median(fs)
    if not (math.isfinite(F) and F > 0):
        return None, False, "远期非法"
    if len(fs) >= 2 and abs(F - spot) > max(25.0, spot * 0.01):
        return F, False, "盘口与Spot未同步"
    return F, True, None


def valid_size(x) -> bool:
    """L1 挂单量有效：有限且 ≥ 0（显式 0 保留为撤单）；None / NaN / Inf / 负数一律无效。"""
    return _fin(x) and x >= 0


def _side(t) -> str | None:
    s = str(t.get("side") or "").strip().lower()
    return "buy" if s in BUY_SIDES else "sell" if s in SELL_SIDES else None


def compute_frame(frame: dict) -> dict:
    """单帧 → 指标。available=False 时不产生指标。"""
    ts, spot = frame["ts"], float(frame["spot"])
    out = {"ts": ts, "spot": spot, "available": False}
    cons = frame.get("contracts") or []
    F, ok, detail = parity_forward(cons, spot, frame.get("is_index"))
    if not ok:
        out["detail"] = detail
        return out
    tau = max(15.0, secs_to_close(ts))
    sqt = math.sqrt(tau / YEAR_S)
    rows, one_sided = [], []
    for c in cons:
        b, a, K = c.get("bid"), c.get("ask"), c.get("strike")
        if not _fin(K) or K <= 0:
            continue
        K = float(K)
        call = c["right"] == "C"
        bsz = c.get("bid_size") if valid_size(c.get("bid_size")) else None
        asz = c.get("ask_size") if valid_size(c.get("ask_size")) else None
        if not _fin(b) or not _fin(a):
            one_sided.append({"call": call, "K": K, "bid": b if _fin(b) else None, "ask": a if _fin(a) else None})
            continue
        mid = (a + b) / 2
        r = solve_iv(mid, F, K, sqt, call) if b > 0 and a >= b else None
        rows.append({"call": call, "K": K, "bid": b, "ask": a, "mid": mid, "iv_d": r, "bsz": bsz, "asz": asz})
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
        return min(60.0, spread / (math.sqrt((bs + as_) / 2.0) + 0.5))       # 有效挂单量 ≥ 0，不再钳负值
    side_liq, pulls_n = {}, {}
    for call in (True, False):
        vals = [liq(r) for r in otm if r["call"] == call]
        # 单边撤空（missing_pulls）：严格 OTM，买一撤空（ask≥0.50 且 bid≤0/缺失）或卖一撤空（bid≥0.50 且 ask≤0/缺失），
        # 每侧最多 3 项；只在深度模式（size_backed）下计罚，纯点差降级路径不加罚项
        pulls = []
        for r in [*rows, *one_sided]:
            if r["call"] != call or not ((r["K"] > F) if call else (r["K"] < F)):
                continue
            b, a = r["bid"], r["ask"]
            bid_pulled = a is not None and a >= 0.50 and (b is None or b <= 0)
            ask_pulled = b is not None and b >= 0.50 and (a is None or a <= 0)
            if bid_pulled or ask_pulled:
                pulls.append(r)
        pulls = pulls[:3]
        pulls_n[call] = len(pulls)
        mx = max(vals) if vals else 0.0
        if pulls and size_backed:   # 惩罚项：min(60, max(1.5×最大值, 4×√(τ/整日))) ——整日 = 6.5h 交易秒数（口径推断，规格未给 T）
            pen = min(60.0, max(mx * 1.5, 4.0 * math.sqrt(tau / (6.5 * 3600.0))))
            vals += [pen] * len(pulls)
        side_liq[call] = (sum(vals) / len(vals)) if vals else None
    zero_size = sum(1 for c in cons if (c.get("bid_size") == 0 and valid_size(c.get("bid_size")))
                    or (c.get("ask_size") == 0 and valid_size(c.get("ask_size"))))
    cpts = [(abs(r["iv_d"][1]), r["iv_d"][0]) for r in good if r["call"] and r["K"] >= F * 0.98]
    ppts = [(abs(r["iv_d"][1]), r["iv_d"][0]) for r in good if not r["call"] and r["K"] <= F * 1.02]
    iv15c, iv15p = _interp_iv(cpts, 0.15), _interp_iv(ppts, 0.15)
    iv25c, iv25p = _interp_iv(cpts, 0.25), _interp_iv(ppts, 0.25)
    clip = lambda x: None if x is None else min(15.0, max(0.2, x / atm_iv))  # noqa: E731
    out.update({"available": True, "F": F, "tau_s": tau, "atm_iv": atm_iv, "size_backed": size_backed,
                "otm_call_liq": side_liq[True], "otm_put_liq": side_liq[False], "zero_size_quotes": zero_size,
                "missing_pulls": {"call": pulls_n[True], "put": pulls_n[False]},
                "call_flex_15d": clip(iv15c), "put_flex_15d": clip(iv15p),
                "rr25": None if iv25c is None or iv25p is None else (iv25c - iv25p) / atm_iv,
                "bfly25": None if iv25c is None or iv25p is None else (0.5 * (iv25c + iv25p) - atm_iv) / atm_iv})
    if out["call_flex_15d"] and out["put_flex_15d"]:
        out["bs_cp"] = out["call_flex_15d"] / out["put_flex_15d"]
    if out["otm_call_liq"] is not None and out["otm_put_liq"] is not None:
        out["otm_cp_liq_ratio"] = out["otm_call_liq"] / max(out["otm_put_liq"], 0.05)
    # Txn Flex（可选）：距现价 >= 5pt 的 OTM 成交，优先主动买、剔除主动卖、优先 premium >= $10k
    # 方向化虚值：Call K ≥ spot+5、Put K ≤ spot−5；成交时点须在 [ts−60s, ts]（无时点 → 拒绝，防未来 / 过时成交）
    quote_iv = {(r["call"], r["K"]): r["iv_d"][0] for r in solved}
    for right, call in (("C", True), ("P", False)):
        buys, unknown = [], []
        for t in frame.get("txns") or []:
            if t.get("right") != right or not _fin(t.get("iv"), t.get("strike")) or t["iv"] <= 0:
                continue
            tts = t.get("ts")
            if not _fin(tts) or not (ts - TXN_MAX_AGE_S <= tts <= ts):
                continue
            k = float(t["strike"])
            if not ((k >= spot + 5) if call else (k <= spot - 5)):
                continue
            sd = _side(t)
            if sd == "sell":
                continue
            qv = quote_iv.get((call, k))
            if qv is None:
                continue
            (buys if sd == "buy" else unknown).append((float(t["iv"]), qv, float(t.get("premium_usd") or 0)))
        cand = buys or unknown                                    # 明确主动买优先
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
        self._states: deque = deque(maxlen=MAX_POINTS)            # (ts, bs_cp_z60 | None)：含不可用帧，作因果状态查询
        self.branch_errors: dict[str, str] = {}
        self.latest: dict = {}                                     # 尚未收到行情：空字典（读取方一律按缺省处理）

    # ---- 公共 ----
    @property
    def ps(self) -> float:
        s = self.points[-1]["spot"] if self.points else 7000.0
        return 1.0 if self.ticker.upper() in ("SPX", "SPXW") else min(1.0, max(0.01, s / 7000.0))

    @property
    def is_index(self) -> bool:
        return self.ticker.upper() in INDEX_TICKERS

    def gap_limit(self) -> float:
        """硬断档阈值固定 90s：低频采样不放宽（规格：近 4 分钟断档 > 90s 禁止触发）。"""
        return GAP_S_FAST

    def low_freq(self) -> bool:
        return bool(self._intervals) and statistics.median(self._intervals) > LOW_FREQ_THRESHOLD_S

    def signal_capability(self) -> dict:
        """采样周期决定信号能力：中位刷新 > 90s 时 4 分钟窗口必然断档 → 信号不可用（API 仍出指标）。"""
        if not self._intervals:
            return {"status": "warming", "median_interval_s": None}
        med = statistics.median(self._intervals)
        if med > GAP_S_FAST:
            return {"status": "unavailable", "median_interval_s": med, "reason": f"采样间隔 {med:.0f}s > {GAP_S_FAST:.0f}s 断档阈值"}
        return {"status": "ok", "median_interval_s": med}

    @staticmethod
    def _tol(back: float) -> float:
        """回看锚点允许的最大额外偏移：1m→30s，3m→60s，4m→80s，5m→100s，15m→180s。"""
        return min(180.0, max(30.0, back / 3.0))

    def _hist(self, t: float, back: float, key: str = None):
        """严格因果：最近一个 ts <= t − back 的点，且不早于 t − back − 容差（缺端点不代填陈旧样本）。"""
        for p in reversed(self.points):
            if p["ts"] <= t - back:
                if p["ts"] < t - back - self._tol(back):
                    return None
                return p if key is None else p.get(key)
        return None

    def state_at(self, at_utc: float) -> dict | None:
        """因果状态：最近一帧 ts <= at_utc 的状态（不可用帧使状态失效）；超过 CROWD_STALE_S 视为失效。"""
        ts_list = [x[0] for x in self._states]
        i = bisect.bisect_right(ts_list, at_utc) - 1
        if i < 0:
            return None
        ts, z = self._states[i]
        if at_utc - ts > CROWD_STALE_S:
            return None
        return {"ts": ts, "bs_cp_z60": z}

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
        m = compute_frame({**frame, "is_index": frame.get("is_index", self.is_index)})
        if not m["available"]:
            self.latest = m
            self._states.append((ts, None))
            return []
        self._derive(m)
        self.points.append(m)
        self.latest = m
        self._states.append((ts, m.get("bs_cp_z60")))
        return self._signals(m)

    def _derive(self, m: dict) -> None:
        ts = m["ts"]
        for side, key in (("call", "otm_call_liq"), ("put", "otm_put_liq")):
            # 基线按同一计分模式（深度 / 纯点差）独立暖机，模式跨越不沿用旧基线
            hist = [p[key] for p in self._window(ts, 300) if p.get(key) is not None and p.get("size_backed") == m.get("size_backed")]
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
        reps = sorted(seen.values(), key=lambda p: p["ts"])
        rts = [p["ts"] for p in reps]
        tol = self._tol(180)

        def anchor(tp):
            """与评分同一定义的 3m 端点：最近一个 ts <= tp − 180 且不早于 tp − 180 − 容差。"""
            j = bisect.bisect_right(rts, tp - 180) - 1
            return reps[j] if j >= 0 and reps[j]["ts"] >= tp - 180 - tol else None
        xa, ya, xr, yr = [], [], [], []
        for p in reps:
            q = anchor(p["ts"])
            if q is None:
                continue
            if p.get("atm_iv") and q.get("atm_iv"):                 # ATM / RR 各按自身完整性计对
                xa.append(p["spot"] - q["spot"]); ya.append(p["atm_iv"] - q["atm_iv"])
            if p.get("rr25") is not None and q.get("rr25") is not None:
                xr.append(p["spot"] - q["spot"]); yr.append(p["rr25"] - q["rr25"])
        ref = self._hist(ts, 180)
        if ref is None:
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
        if len(xa) >= 20 and m.get("atm_iv") and ref.get("atm_iv"):
            sa, ia, sda = fit(xa, ya, -0.02, 0.0)
            m["res_atm_z"] = ((m["atm_iv"] - ref["atm_iv"]) - (ia + sa * dx)) / max(sda, 0.004)
        if len(xr) >= 20 and m.get("rr25") is not None and ref.get("rr25") is not None:
            sr, ir, sdr = fit(xr, yr)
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
        self.branch_errors = {}

        def fire(name, cond, reset=False, extra=None):
            if reset:
                self._armed[name] = True
            if name == "put_liq_repel" and not m.get("size_backed"):
                return                                   # 硬护栏：无真实深度严禁 put_liq_repel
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

        def branch(name, fn):
            """逐分支隔离：缺值分支跳过并留诊断，不截断同帧其余信号。"""
            try:
                fn()
            except Exception as e:  # noqa: BLE001
                self.branch_errors[name] = f"{type(e).__name__}: {e}"

        p1m = self._hist(t, 60)

        def b1():
            if z is not None and exc is not None and c["ret15"] is not None and c["ret5"] is not None:
                fire("late_rich_calls_top", c["tail"] and not bil and c["ret15"] >= 6 * ps and c["ret5"] >= 0 and z >= 1.5 and exc >= 0.02,
                     reset=(z < 0.8 or exc < 0.005))

        def b2():
            w3 = self._window(t, 180)
            if not (pf and cf and p1m and p1m.get("put_flex_15d") and p1m.get("call_flex_15d") and len(w3) >= 3
                    and c["ret15"] is not None):
                return
            now_over = pf > cf + 0.010
            prev_over = p1m["put_flex_15d"] > p1m["call_flex_15d"] + 0.010
            pmin = min(p["put_flex_15d"] for p in w3 if p.get("put_flex_15d"))
            cmax = max(p["call_flex_15d"] for p in w3 if p.get("call_flex_15d"))
            fire("late_put_flex_overtake_bear",
                 c["tail"] and not bil and c["pos30"] >= 0.65 and c["rng30"] >= 8 * ps and c["ret15"] >= 4 * ps
                 and now_over and not prev_over and pf - pmin >= 0.030 and cmax - cf >= 0.015, reset=not now_over)

        def b3():
            # 时间顺序：t−4m → t−1m 急跌且 IV 上涨（证据限定在第一段），t−1m → t 反弹且 IV 回落
            w4 = self._window(t, 240)
            p4 = self._hist(t, 240)
            if not (p1m and p4 and c["ret1"] is not None and len(w4) >= 6 and m.get("res_rr25_z") is not None
                    and p1m.get("rr25") is not None and m.get("rr25") is not None and p1m.get("atm_iv") and p4.get("atm_iv")):
                return
            drop = p1m["spot"] - p4["spot"]
            seg1 = [p["atm_iv"] for p in self.points if p4["ts"] <= p["ts"] <= p1m["ts"] and p.get("atm_iv")]
            pk = max(seg1) if seg1 else None
            cond = (c["pos30"] <= 0.25 and c["rng30"] >= 8 * ps and drop <= -4 * ps and c["ret1"] >= 0.5 * ps
                    and pk and pk / p4["atm_iv"] - 1 >= 0.03 and m["atm_iv"] / p1m["atm_iv"] - 1 <= -0.02
                    and m["rr25"] - p1m["rr25"] >= 0.015 and m["res_rr25_z"] >= 0.5)
            fire("vol_crush_turn_confirm", bool(cond), reset=c["pos30"] > 0.5)

        def b4():
            w10 = [p for p in self._window(t, 600) if p.get("bs_cp_z60") is not None and p.get("bs_cp_exc") is not None]
            w10f = [p for p in self._window(t, 600) if p.get("put_flex_15d")]
            if not (z is not None and pf and w10 and w10f and m.get("res_rr25_z") is not None and c["ret15"] is not None
                    and c["ret1"] is not None):
                return
            low = min(w10, key=lambda p: p["bs_cp_z60"])
            was = low["bs_cp_z60"] <= -1.5 and low["bs_cp_exc"] <= -0.025
            pk_pf = max(p["put_flex_15d"] for p in w10f)
            fire("late_put_exhaustion_bull",
                 c["tail"] and not bil and c["pos30"] <= 0.25 and c["rng30"] >= 10 * ps and c["ret15"] <= -6 * ps and was
                 and z - low["bs_cp_z60"] >= 0.8 and pk_pf - pf >= 0.008 and m["res_rr25_z"] >= 1.0 and c["ret1"] >= 0.3 * ps,
                 reset=z > -0.5)

        def b5():
            w30 = self._window(t, 1800)
            if not (c["since_open"] >= 20 and c["stc"] >= 45 * 60 and len(w30) >= 20 and m.get("atm_iv")):
                return
            rich = sum(1 for p in w30 if (p.get("put_flex_15d") or 0) >= 1.12 and (p.get("call_flex_15d") or 9) <= 1.00) / len(w30)
            # 重复测试：区分连续停留与离开后重测——至少两次进入低位区，两次之间离开 ≥ MIN_RETEST_S，首末次相隔 ≥ 8 分钟
            visits, inside, left_at = [], False, None
            for p in w30:
                z_in = p["spot"] - c["lo30"] <= 6 * ps
                if z_in and not inside and (left_at is None or p["ts"] - left_at >= MIN_RETEST_S):
                    visits.append(p["ts"])
                if not z_in and inside:
                    left_at = p["ts"]
                inside = z_in
            retest = len(visits) >= 2 and (visits[-1] - visits[0]) / 60 >= 8
            p3 = self._hist(t, 180)
            iv20 = max((p["atm_iv"] for p in self._window(t, 1200) if p.get("atm_iv")), default=None)
            cond = (rich >= 0.75 and retest and c["rng30"] >= 10 * ps and 3 * ps <= m["spot"] - c["lo30"] <= 14 * ps
                    and p3 is not None and m["spot"] - p3["spot"] >= 3 * ps and iv20 and m["atm_iv"] / iv20 - 1 <= -0.05)
            fire("rich_puts_floor_accum_bull", bool(cond), reset=rich < 0.5)

        def b6():
            if not (c["since_open"] >= 15 and c["stc"] > 25 * 60 and z is not None and p1m and m.get("res_atm_z") is not None
                    and m.get("res_rr25_z") is not None):
                return
            p4 = self._hist(t, 240)
            if p4 is None:
                return
            surge3 = p1m["spot"] - p4["spot"]
            fire("spot_up_vol_up_resid", z >= 0 and c["pos30"] >= 0.75 and c["rng30"] >= 8 * ps and surge3 >= 4 * ps
                 and c["ret1"] is not None and c["ret1"] <= -0.3 * ps and m["res_atm_z"] >= 1.2 and m["res_rr25_z"] <= -0.8,
                 reset=c["pos30"] < 0.5)

        def b7():   # 撤单排斥 vs 流动性真空
            cs, psg, asym = m.get("call_liq_surge"), m.get("put_liq_surge"), m.get("liq_asym")
            if cs is None or psg is None or asym is None or bil:
                return
            ratio_cp = m.get("otm_cp_liq_ratio") or 0.0
            pc = (1.0 / ratio_cp) if ratio_cp > 0 else 0.0           # put/call 点差比
            if m["size_backed"]:
                fire("call_liq_repel", cs >= 1.55 and asym >= 1.35 and ratio_cp >= 1.35, reset=cs < 1.2)
                fire("put_liq_repel", psg >= 1.55 and (1.0 / max(asym, 1e-9)) >= 1.35 and pc >= 1.35, reset=psg < 1.2)
            else:   # 严禁 put_liq_repel：纯点差 Put 暴涨 = 下行流动性真空，不是支撑
                fire("put_liq_vacuum_watch", psg >= 1.85 and (1.0 / max(asym, 1e-9)) >= 1.65 and pc >= 1.65, reset=psg < 1.3,
                     extra={"hint": "下行流动性真空，慎接飞刀"})

        for name, fn in (("1", b1), ("2", b2), ("3", b3), ("4", b4), ("5", b5), ("6", b6), ("7", b7)):
            branch(name, fn)
        branch("8", lambda: self._txn_branches(m, fire, z))
        return fired

    def _txn_branches(self, m: dict, fire, z) -> None:
        """第 8 条：OTM 主动买尖峰 → 60 秒内二分支确认。
        (a) 同侧 bs_flex 抬升 >= max(0.06, 5%) 或对侧流动性抽离 >= 1.20x → mm_skew_reprice_bear/bull；
        (b) 60 秒到期仍未重定价，且处于极值区、ATM IV 回落 <= -2% → txn_call/put_exhaustion。
        15m 中位阈值只用历史帧（不含当前尖峰），不足 3 个样本用保底 1.85；确认窗口严格 ≤ 60s；新尖峰重新解锁同侧两个信号。"""
        t = m["ts"]
        for side, key in (("call", "txn_call"), ("put", "txn_put")):
            tx = m.get(key)
            if not tx or tx["premium_usd"] < 20_000 or tx["iv_excess"] < 0.03:
                continue
            hist = [p[key]["txn_flex"] for p in self._window(t, 900) if p.get(key) and p is not m and p["ts"] < t]
            base = max(1.85, 1.45 * statistics.median(hist)) if len(hist) >= TXN_MIN_HIST else 1.85
            if tx["txn_flex"] >= base and not any(q["side"] == side and t - q["ts"] < TXN_PENDING_S for q in self._pending):
                for nm in (("mm_skew_reprice_bear", "txn_call_exhaustion") if side == "call" else ("mm_skew_reprice_bull", "txn_put_exhaustion")):
                    self._armed[nm] = True
                self._pending.append({"side": side, "ts": t, "atm_iv": m["atm_iv"],
                                      "flex": m.get("call_flex_15d" if side == "call" else "put_flex_15d"),
                                      "opp_liq": m.get("otm_put_liq" if side == "call" else "otm_call_liq"), "done": False})
        keep = []
        for q in self._pending:
            age = t - q["ts"]
            if age > TXN_PENDING_S:
                continue                                             # 过时确认一律作废（无额外宽限）
            flex_now = m.get("call_flex_15d" if q["side"] == "call" else "put_flex_15d")
            opp_now = m.get("otm_put_liq" if q["side"] == "call" else "otm_call_liq")
            repriced = age > 0 and (bool(q["flex"] and flex_now and flex_now - q["flex"] >= max(0.06, 0.05 * q["flex"])) or bool(
                q["opp_liq"] and opp_now and opp_now / max(q["opp_liq"], 1e-9) >= 1.20))
            if repriced and not q["done"]:
                fire("mm_skew_reprice_bear" if q["side"] == "call" else "mm_skew_reprice_bull", True, extra={"spike_ts": q["ts"]})
                q["done"] = True
            elif age >= TXN_PENDING_S and not q["done"]:
                extreme = z is not None and ((q["side"] == "call" and z >= 1.5) or (q["side"] == "put" and z <= -1.5))
                if extreme and m.get("atm_iv") and m["atm_iv"] / q["atm_iv"] - 1 <= -0.02:
                    fire("txn_call_exhaustion" if q["side"] == "call" else "txn_put_exhaustion", True, extra={"spike_ts": q["ts"]})
                q["done"] = True
            if not q["done"]:
                keep.append(q)
        self._pending = keep

    # ---- 对外 ----
    def snapshot(self) -> dict:
        m = getattr(self, "latest", None) or {}
        return {"ticker": self.ticker, "safety": "仅观察 · 非建议", "latest": m, "low_freq_sampling": self.low_freq(),
                "gap_limit_s": self.gap_limit(), "signal_capability": self.signal_capability(),
                "branch_errors": dict(self.branch_errors), "signals": list(self.signals)[-50:], "points": len(self.points)}


def evaluate_microstructure_resonance(engine: "LiqFlexEngine | dict", at_utc: float, market_side: str) -> dict:
    """过去 600s 内 6 类方向性信号与 market_side（'up'|'down'）的共振：aligned / opposed / neutral。"""
    """拥挤度同样严格因果：取 ts <= at_utc 的最近一帧状态（不可用帧使其失效，距 at_utc > 90s 视为陈旧），
    绝不读查询时点之后的 latest。字典输入须带帧时间。"""
    if isinstance(engine, LiqFlexEngine):
        sigs = list(engine.signals)
        st = engine.state_at(at_utc)
    else:
        sigs = list(engine.get("signals", []))
        lt = engine.get("latest") or {}
        lts = lt.get("ts")
        st = ({"ts": lts, "bs_cp_z60": lt.get("bs_cp_z60") if lt.get("available", True) else None}
              if _fin(lts) and lts <= at_utc and at_utc - lts <= CROWD_STALE_S else None)
    want = "BULL" if market_side == "up" else "BEAR"
    recent = [s for s in sigs if s["name"] in DIRECTIONAL and at_utc - 600 <= s["ts"] <= at_utc]
    same = any(s["direction"] == want for s in recent)
    opp = any(s["direction"] not in (want, "WATCH") for s in recent)
    z = (st or {}).get("bs_cp_z60")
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
                     "bid_size": None if chain.bid_sz is None or not valid_size(float(chain.bid_sz[i])) else float(chain.bid_sz[i]),
                     "ask_size": None if chain.ask_sz is None or not valid_size(float(chain.ask_sz[i])) else float(chain.ask_sz[i])})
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
            if valid_size(float(chain.bid_sz[i])) and valid_size(float(chain.ask_sz[i])):
                valid += 1
    ok = valid >= max(2, n // 3)
    return {"size_backed": bool(ok), "valid_size": valid, "valid_quotes": n,
            "reason": None if ok else "有效挂单量样本占比不足 max(2, 有效合约数//3)"}
