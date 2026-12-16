"""采集健康：docs/specs/p1-feed-health.md（公式转写表 + 对照表）。

- Hawkes φ-Accrual 看门狗（图 30/23/25）：
  R_last ← R_last·e^{−β(t_k−t_{k−1})} + α（事件到达时）
  φ(t) = 0.43429448 × [μ_cal(t)·Δt + (R_last/β)(1 − e^{−βΔt})]，α=2、β=5
  SUSPECT Φ=4.0、STALE Φ=6.0（图 45/50/52）。
- 休市时同时清 R_last 与 last_event_ts（对照表「修正」行）。
- μ_cal 日内调制（降级行）：开盘 30 分钟 ×5、尾盘 30 分钟 ×3、11:30–14:30 ×0.5；盘前/盘后封顶 0.03；夜盘封顶 0.01。
- 去相关抖动退避（图 58）：d_i = min(D_cap, U(D_base, 3·d_{i−1}))，D_base=500 ms，D_cap=15 s。
- 单实例租约（3.3 Close 4409，单机版）：内核文件锁 data/hub.lease + 单调 fencing epoch。
"""
from __future__ import annotations

import math
import os
import random
from dataclasses import dataclass
from datetime import datetime, time
from pathlib import Path

from app.engine.clock import is_trading_day
from app.timeutil import ET

ALPHA, BETA = 2.0, 5.0
PHI_SUSPECT, PHI_STALE = 4.0, 6.0
LOG10E = 0.43429448
D_BASE, D_CAP = 0.5, 15.0


def decorrelated_backoff(prev: float, rng: random.Random | None = None) -> float:
    r = rng or random
    return min(D_CAP, r.uniform(D_BASE, max(D_BASE, prev * 3)))


def session_of(now: datetime) -> str:
    """p1 2.2：正股 04:00–09:30 盘前、09:30–16:00 RTH、16:00–20:00 盘后；周一至周四 20:00–21:00 维护；
    其余工作日夜间为 overnight（23/5）；非交易日 closed。"""
    n = now.astimezone(ET)
    t = n.time()
    if not is_trading_day(n.date()):
        # 周日 21:00 起夜盘（对应下周一交易日）
        if n.weekday() == 6 and t >= time(21, 0):
            return "overnight"
        return "closed"
    if time(9, 30) <= t < time(16, 0):
        return "rth"
    if time(4, 0) <= t < time(9, 30):
        return "pre"
    if time(16, 0) <= t < time(20, 0):
        return "post"
    if time(20, 0) <= t < time(21, 0):
        return "maintenance" if n.weekday() <= 3 else "closed"
    if t >= time(21, 0):
        return "overnight" if n.weekday() <= 3 else "closed"  # 周五晚不开
    return "overnight"  # 00:00–04:00


def mu_cal(base_mu: float, now: datetime) -> float:
    s = session_of(now)
    if s in ("closed", "maintenance"):
        return 0.0
    if s == "overnight":
        return min(base_mu, 0.01)
    if s in ("pre", "post"):
        return min(base_mu, 0.03)
    t = now.astimezone(ET).time()
    if t < time(10, 0):
        return base_mu * 5
    if t >= time(15, 30):
        return base_mu * 3
    if time(11, 30) <= t < time(14, 30):
        return base_mu * 0.5
    return base_mu


@dataclass
class HawkesPhiWatchdog:
    base_mu: float
    alpha: float = ALPHA
    beta: float = BETA
    r_last: float = 0.0
    last_event_ts: float | None = None
    events: int = 0

    def on_event(self, ts: float) -> None:
        if self.last_event_ts is not None:
            self.r_last = self.r_last * math.exp(-self.beta * max(0.0, ts - self.last_event_ts))
        self.r_last += self.alpha
        self.last_event_ts = ts
        self.events += 1

    def phi(self, ts: float, mu: float) -> float:
        if self.last_event_ts is None:
            return 0.0
        dt = max(0.0, ts - self.last_event_ts)
        return LOG10E * (mu * dt + (self.r_last / self.beta) * (1.0 - math.exp(-self.beta * dt)))

    def suspend(self) -> None:
        """休市：清 R_last 与 last_event_ts，避免开盘第一次评估跨越整个休市期误报 STALE。"""
        self.r_last, self.last_event_ts = 0.0, None

    def state(self, ts: float, now: datetime) -> dict:
        mu = mu_cal(self.base_mu, now)
        if mu == 0.0:
            self.suspend()
            return {"state": "CALENDAR_CLOSED", "phi": 0.0, "mu": 0.0, "events": self.events}
        p = self.phi(ts, mu)
        st = "STALE" if p >= PHI_STALE else "SUSPECT" if p >= PHI_SUSPECT else "OK"
        if self.last_event_ts is None:
            st = "WAITING"
        return {"state": st, "phi": round(p, 3), "mu": mu, "events": self.events,
                "timeout_suspect_s": timeout_for(PHI_SUSPECT, mu, self.r_last, self.beta),
                "timeout_stale_s": timeout_for(PHI_STALE, mu, self.r_last, self.beta)}


def timeout_for(phi_target: float, mu: float, r_last: float, beta: float = BETA) -> float | None:
    """反解 φ(Δt)=Φ 的等效超时（单调递增，二分）。"""
    if mu <= 0 and r_last <= 0:
        return None
    f = lambda dt: LOG10E * (mu * dt + (r_last / beta) * (1 - math.exp(-beta * dt))) - phi_target  # noqa: E731
    lo, hi = 0.0, 1.0
    while f(hi) < 0:
        hi *= 2
        if hi > 1e9:
            return None
    for _ in range(100):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if f(mid) < 0 else (lo, mid)
    return round(hi, 3)


class LeaderLease:
    """单机单实例租约：在数据根目录（必须已存在）持有内核文件锁；epoch 单调递增并持久化。"""

    def __init__(self, data_root: Path, name: str = "hub.lease"):
        self.path = Path(data_root) / name
        self.epoch_path = Path(data_root) / f"{name}.epoch"
        self._fh = None
        self.epoch: int | None = None

    def acquire(self) -> bool:
        if self._fh is not None:
            return True
        if not self.path.parent.is_dir():
            raise FileNotFoundError(f"数据根目录不存在: {self.path.parent}")
        fh = open(self.path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        self._fh = fh
        prev = 0
        try:
            prev = int(self.epoch_path.read_text().strip() or 0)
        except (OSError, ValueError):
            pass
        self.epoch = prev + 1
        self.epoch_path.write_text(str(self.epoch))
        return True

    @property
    def held(self) -> bool:
        return self._fh is not None

    def release(self) -> None:
        if self._fh is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                self._fh.seek(0)
                try:
                    msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        finally:
            self._fh.close()
            self._fh = None
