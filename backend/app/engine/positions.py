"""做市商带符号净持仓 Q̂ 的动态递推（规格 1.1 §3.A）与开平仓概率 η（规格 2.2 §3.3）。纯计算，无 I/O。

  Q̂(0)      = clip( Q̂_eod_est · OI_{T+1} / max(OI_eod_est, 1), −OI_{T+1}, +OI_{T+1} )
  OI_live(t) = max(0, OI_{T+1} + Σ V·η)
  Q̂_flow(t) = clip( Q̂(0) − Σ d·V, −OI_live(t), +OI_live(t) )      d = 客户主动方向（买 +1 / 卖 −1）

两个求和与成交顺序无关、限幅只作用在最终值上，所以每个合约只需累计 Σ V·η 与 Σ d·V。
没有上一交易日收盘估计的合约，Q̂(0) 用 Naive 初值（module1-implementation A 节），并计数标明。

数据源是夜航社 flow 推送（聚合订单），与原文 OPRA 逐笔的差异见 DEGRADATIONS。
"""
from __future__ import annotations

import math
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import date, time

import numpy as np

from app.engine.clock import OPEN_T, annual_minutes, pm_close_remaining, remaining_minutes
from app.engine.exposures import Chain
from app.engine.orderflow import Print, classify_option_tick
from app.timeutil import ET

RTH_END = time(16, 15)
REVISION_KEEP = 100_000  # 每标的保留最近多少单的贡献，用于同一聚合单被上游修订时先减旧值
ZERO_DTE_BASES = ("oi", "volume", "synthetic_oi")
MODES = ("naive", "orderflow")
DEGRADATIONS = (
    "无 OPRA 条件码：连带正股的成交已剔除，交叉盘无法识别",
    "方向用四级分类器；判不出方向的成交只计入持仓变化，不计入做市商方向",
    "多腿组合不做单腿方向分类，整单不进递推",
    "无逐笔报价 IV：开仓概率中的 IV 跳变项取 0",
)


def open_probability(q_trade: float, oi_t1: float, prior_vol: float, abs_delta: float | None, dte: int,
                     min_of_day: float, side_dir: int, iv_pop_bps: float = 0.0) -> tuple[float, float]:
    """规格 2.2 §3 原文 infer_open_close_probability 的数值部分 → (P(Open), η = 2P−1)。
    abs_delta 缺失时虚实度项取 0（不猜）。"""
    cap = oi_t1 + prior_vol
    if q_trade > cap:
        g = (q_trade - cap) / q_trade
        p = g + (1.0 - g) * 0.75
    else:
        voi = 0.20 * math.tanh((prior_vol + q_trade) / (oi_t1 + 50.0) - 1.0)
        mny = 0.0 if abs_delta is None else 0.12 if abs_delta < 0.40 else -0.20 if abs_delta > 0.75 else 0.0
        d = 0.08 if dte >= 7 else -0.12 if 1 <= dte <= 2 else 0.15 if dte == 0 and min_of_day < 120 else 0.0
        tod = -0.35 if dte == 0 and min_of_day >= 330 else -0.10 if min_of_day <= 30 or min_of_day >= 360 else 0.05
        iv = 0.10 if side_dir * iv_pop_bps > 20.0 else 0.0
        p = min(0.98, max(0.05, 0.50 + voi + mny + d + tod + iv))
    return p, 2.0 * p - 1.0


def _delta_scalar(S: float, K: float, tau: float, iv: float, call: bool, r: float, q: float) -> float:
    """单合约 BSM Δ（逐笔路径用标量版；与 greeks.greeks 的 delta 同式，测试对照）。"""
    sv = max(iv, 1e-4) * math.sqrt(tau)
    d1 = (math.log(S / K) + (r - q) * tau) / sv + 0.5 * sv
    dq = math.exp(-q * tau)
    return dq * 0.5 * math.erfc(-d1 / math.sqrt(2)) if call else -dq * 0.5 * math.erfc(d1 / math.sqrt(2))


Key = tuple  # (到期日, 是否 Call, 行权价)


def contract_key(expiry: date, is_call: bool, strike: float) -> Key:
    return expiry, bool(is_call), round(float(strike), 3)


def project_q0(q_eod, oi_eod, oi):
    """盘前边界投影 Q̂(0)。"""
    return np.clip(q_eod * oi / np.maximum(oi_eod, 1.0), -oi, oi)


def live_position(q0, oi, sum_eta, sum_flow):
    """(OI_live, Q̂_flow)。"""
    oi_live = np.maximum(0.0, oi + sum_eta)
    return oi_live, np.clip(q0 - sum_flow, -oi_live, oi_live)


@dataclass
class DayPositions:
    """单标的单交易日的头寸状态（可 pickle）。按合约代码记账，同一 (到期,权别,行权价) 的多个代码（SPX/SPXW）对外合并。"""
    ticker: str
    day: date
    base: dict[Key, tuple[float, float]] = field(default_factory=dict)  # 上一交易日收盘估计 (Q̂_eod, OI_eod)
    cursor: int = 0                                                     # flow_live 已处理到的 rowid
    rows: dict[str, list] = field(default_factory=dict)  # 代码 -> [key, OI_T1, ΣVη, Σd·V, ΣV, 累计成交量]
    counts: dict[str, int] = field(default_factory=dict)
    _last: dict[str, tuple] = field(default_factory=dict)
    _recent: OrderedDict = field(default_factory=OrderedDict)
    _tau_days: dict[date, float] = field(default_factory=dict)

    def _bump(self, k: str) -> None:
        self.counts[k] = self.counts.get(k, 0) + 1

    def _tau(self, expiry: date, ts) -> float:
        """同一天内 τ 只差「今天剩余分钟」：未来整日部分按到期日缓存。"""
        et = ts.astimezone(ET)
        year = annual_minutes(self.ticker)
        session = year // 252
        left = remaining_minutes(self.day, et, session)
        if expiry not in self._tau_days:
            self._tau_days[expiry] = remaining_minutes(expiry, et, session) - left
        return max(self._tau_days[expiry] + left, 1.0) / year

    def ingest(self, p: Print, oi_t1: float | None, session_volume: float | None, *, delta_lookup=None,
               spot: float | None = None, r: float = 0.0, q: float = 0.0) -> str:
        old = self._recent.pop(p.uid, None)
        if old is not None:  # 上游修订：先撤销
            c = self.rows[old[0]]
            c[2] -= old[1]
            c[3] -= old[2]
            c[4] -= old[3]
        if p.cond in {"c", "d", "h"}:
            self._bump("skip_cross")
            return "skip_cross"
        if p.stock_leg:
            self._bump("skip_stock_leg")
            return "skip_stock_leg"
        if p.multi_leg:
            self._bump("skip_multi_leg")
            return "skip_multi_leg"
        et = p.ts.astimezone(ET)
        if et.date() != self.day or not (OPEN_T <= et.time() <= RTH_END):
            self._bump("skip_non_rth")
            return "skip_non_rth"
        pm_0dte = p.expiry == self.day and p.contract.upper().removeprefix("O:").startswith("SPXW")
        pm_remaining = pm_close_remaining(et) if pm_0dte else None
        if pm_remaining is not None and pm_remaining <= 0:
            self._bump("skip_non_rth")
            return "skip_non_rth"
        if oi_t1 is None:
            self._bump("skip_no_oi")
            return "skip_no_oi"
        c = self.rows.get(p.contract)
        if c is None:
            c = self.rows[p.contract] = [contract_key(p.expiry, p.is_call, p.strike), float(oi_t1), 0.0, 0.0, 0.0, 0.0]
        prior = max(0.0, session_volume - p.size) if session_volume is not None else c[4]
        prev = self._last.get(p.contract)
        last_diff = None if prev is None else prev[0] if abs(prev[0] - p.price) > 1e-9 else prev[1]
        if prev is None:
            self._last[p.contract] = (p.price, None)
        elif abs(prev[0] - p.price) > 1e-9:
            self._last[p.contract] = (p.price, prev[0])
        d = 0 if p.bid is None or p.ask is None else classify_option_tick(
            p.price, p.bid, p.ask, p.bid_sz, p.ask_sz, last_diff)[1]
        S, delta = p.spot or spot, None
        if p.iv and p.iv > 0 and S and S > 0:  # 成交当时的 IV 与现价；重启重放结果一致
            tau = (max(pm_remaining, 1.0) / annual_minutes(self.ticker)
                   if pm_remaining is not None else self._tau(p.expiry, p.ts))
            delta = _delta_scalar(S, p.strike, tau, p.iv, p.is_call, r, q)
        elif delta_lookup is not None:
            delta = delta_lookup(p.ticker, p.expiry, p.is_call, p.strike)
        self._bump("buy" if d > 0 else "sell" if d < 0 else "no_side")
        if delta is None:
            self._bump("no_delta")
        mod = et.hour * 60 + et.minute - 570
        _, eta = open_probability(p.size, c[1], prior, None if delta is None else abs(delta),
                                  (p.expiry - self.day).days, mod, d)
        v_eta, v_flow = p.size * eta, d * p.size
        c[2] += v_eta
        c[3] += v_flow
        c[4] += p.size
        c[5] = max(c[5], session_volume or 0.0, c[4])
        self._recent[p.uid] = (p.contract, v_eta, v_flow, p.size)
        if len(self._recent) > REVISION_KEEP:
            self._recent.popitem(last=False)
        return "ok"

    # ---------------- 输出 ----------------
    def by_key(self) -> dict[Key, np.ndarray]:
        """key → [OI_T1, ΣVη, Σd·V, ΣV, 累计成交量]，多代码相加。"""
        out: dict[Key, np.ndarray] = {}
        for k, *v in self.rows.values():
            out[k] = out[k] + v if k in out else np.array(v)
        return out

    def coverage(self) -> float | None:
        """本机收到的张数 / 同合约累计成交量：< 1 表示当日有未采集到的成交（断线、晚启动）。"""
        tot = sum(c[5] for c in self.rows.values())
        return min(1.0, sum(c[4] for c in self.rows.values()) / tot) if tot > 0 else None

    def eod_estimate(self) -> dict[Key, tuple[float, float]]:
        """收盘估计 (Q̂_eod, OI_eod)，作下一交易日的 base。当日没有成交的合约沿用旧估计；已到期的丢弃。"""
        out = {k: v for k, v in self.base.items() if k[0] > self.day}
        for k, (oi, se, sf, *_rest) in self.by_key().items():
            if k[0] <= self.day:
                continue
            q0 = float(project_q0(*self.base[k], oi)) if k in self.base else (oi if k[1] else -oi)
            live, qf = live_position(q0, oi, se, sf)
            out[k] = (float(qf), float(live))
        return out


def dealer_positions(chain: Chain, state: DayPositions | None, *, today: date) -> dict:
    """把状态对齐到链 → 各口径 Q̂ 数组。

    naive：±OI；0DTE 合约可改基数 volume（±当日成交量）或 synthetic_oi（±OI_live，D7：Naive 符号 × OI_live）。
    orderflow：Q̂_flow（OI_{T+1} 取链上值；0DTE 基数不适用）。没有 state → synthetic / orderflow 为 None。
    """
    n = len(chain)
    sign = np.where(chain.is_call, 1.0, -1.0)
    oi = np.asarray(chain.oi, dtype=float)
    if not np.all(np.isfinite(oi)) or np.any(oi < 0):
        # 不再 nan_to_num：NaN→0 会伪装零风险、Inf→float64 最大值会溢出、负 OI 翻转符号。上游 preprocess 应已剔除。
        raise ValueError("dealer_positions: OI 含 NaN/Inf 或负值，请先经 preprocess 清洗")
    raw_vol = np.asarray(chain.volume, dtype=float)
    if np.any(np.isinf(raw_vol)) or np.any(np.nan_to_num(raw_vol, nan=0.0) < 0):
        raise ValueError("dealer_positions: volume 含 Inf 或负值")
    is0 = np.array([e == today for e in chain.expiry], dtype=bool)
    vol = np.where(np.isfinite(raw_vol), raw_vol, 0.0)          # 缺失成交量 → 0，并单独计数
    volume_missing = int((~np.isfinite(raw_vol)).sum())
    out = {"is_0dte": is0, "naive:oi": sign * oi, "naive:synthetic_oi": None, "orderflow": None,
           "calibrated": 0, "naive_init": n, "volume_missing": volume_missing}
    if state is not None:
        agg = state.by_key()
        groups: dict[Key, list[int]] = {}
        for i in range(n):
            groups.setdefault(contract_key(chain.expiry[i], chain.is_call[i], chain.strike[i]), []).append(i)
        q0, se, sf = sign * oi, np.zeros(n), np.zeros(n)
        cal = 0
        for k, idx in groups.items():
            tot = oi[idx].sum()
            a, b = agg.get(k), state.base.get(k)
            for i in idx:  # 同键多合约（SPX 与 SPXW 同日到期）按 OI 占比分摊
                w = 1.0 if len(idx) == 1 else oi[i] / tot if tot > 0 else 1.0 / len(idx)
                if a is not None:
                    se[i], sf[i] = a[1] * w, a[2] * w
                    if len(idx) == 1:
                        vol[i] = max(vol[i], a[4])  # 两边都是当日累计成交量，取更新的
                if b is not None:
                    q0[i] = project_q0(b[0] * w, b[1] * w, oi[i])
                    cal += 1
        live, qf = live_position(q0, oi, se, sf)
        out.update({"naive:synthetic_oi": np.where(is0, sign * live, sign * oi), "orderflow": qf,
                    "calibrated": cal, "naive_init": n - cal})
    out["naive:volume"] = np.where(is0, sign * vol, sign * oi)
    return out
