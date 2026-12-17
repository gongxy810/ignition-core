"""5.4 鲸鱼扫单：flow_live（夜航社逐笔期权流）→ cluster_sweeps 所需 fill 的本地代理。

口径（均为 [工程口径]，不是规格原值）：
- 方向 d_full：side=at_ask → +1，at_bid → −1；其余（mid / 无）无法定方向，剔除。
- is_multileg / d_strict：leg_count>1 或 strategy 非空 → 多腿；d_strict = 非多腿。
- Δ：用行内 min_iv_pct、行权价、标的价（SPX 行没有标的价 → 由调用方 spot_at 提供）做 Black-Scholes 推导；
  τ 复用 clock.tau_years 的交易分钟时钟（含 τ_eff 下界，0DTE 午后不再被日历天下限 0.5/365 高估），r 用统一配置利率（调用方传入）。
- richness：(成交均价 − NBBO 中价) × 方向。 prior_vol = session_volume − 本笔张数。
- has_iso：flow 只有桶级 has_sweep 标记，没有逐笔 ISO / 交易所 / 条件 → exchange=None；has_iso=True 仅为让下游 cluster 放行的
  代理值，同时显式输出 proxy_mode=True / venue_verified=False，规格要求的 ≥3 家场所无法验证；lambda 恒 1.0。
- sweep_prem_5m 的 ToD 基线：本地没有历史，线上从落库那天起逐日累积（tod_bucket sweep_prem_*），样本满 2 天才可算 Z。
"""
from __future__ import annotations

import math
from collections import Counter
from datetime import datetime, timedelta

from app.engine.clock import YEAR_MIN, tau_years
from app.timeutil import ET


def _bs_delta(is_call: bool, s: float, k: float, iv: float, dte: float, r: float = 0.04, *,
              tau: float | None = None) -> float | None:
    """tau（年）显式给出时用之（交易分钟时钟）；否则回退日历天 max(dte,0.5)/365（仅旧调用方）。"""
    if not (s > 0 and k > 0 and iv > 0):
        return None
    if tau is None:
        tau = max(dte, 0.5) / 365.0
    tau = max(float(tau), 1e-9)
    d1 = (math.log(s / k) + (r + iv * iv / 2) * tau) / (iv * math.sqrt(tau))
    cdf = 0.5 * (1 + math.erf(d1 / math.sqrt(2)))
    return cdf if is_call else cdf - 1.0


def _trade_tau(ts: datetime, dte, mins_per_year: float) -> float | None:
    try:
        n = ts.astimezone(ET)
        return tau_years(n.date() + timedelta(days=int(round(float(dte or 0)))), n, mins_per_year)
    except Exception:  # noqa: BLE001 — 日历异常：回退旧口径
        return None


def sweep_proxy_fills(rows: list[dict], spot_at=None, *, r: float = 0.04, mins_per_year: float = YEAR_MIN) -> tuple[list[dict], Counter]:
    """flow_live 行 → cluster_sweeps 需要的 fill（能由已有字段推出的就推，推不出的计入 lacking）。"""
    out, lacking = [], Counter()
    rate = r
    for r in rows:
        side = r.get("side")
        if side not in ("at_ask", "at_bid"):
            lacking["side 非 at_ask/at_bid（无法定方向 d_full）"] += 1
            continue
        try:
            ts = datetime.fromisoformat(str(r["occurred_at"]).replace("Z", "+00:00"))
            right = r["right"] == "C"
            size, prem = float(r["contracts"]), float(r["premium_usd"])
            bid, ask, fill = r.get("nbbo_bid_usd"), r.get("nbbo_ask_usd"), r.get("avg_fill_usd")
        except (KeyError, TypeError, ValueError):
            lacking["关键字段缺失"] += 1
            continue
        mid = (bid + ask) / 2 if bid is not None and ask is not None else None
        d = 1 if side == "at_ask" else -1
        multi = bool((r.get("leg_count") or 0) > 1 or r.get("strategy"))
        und = r.get("underlying_price_usd") or (spot_at(ts) if spot_at else 0)   # SPX 行不带标的价：用该分钟 1m 收盘
        delta = _bs_delta(right, und or 0, r.get("min_strike_usd") or 0,
                          r.get("min_iv_pct") or 0, r.get("min_dte") or 0, rate,
                          tau=_trade_tau(ts, r.get("min_dte"), mins_per_year))
        out.append({"symbol": r["contract_symbol"], "id": r["aggregate_id"], "ts_ms": int(ts.timestamp() * 1000),
                    "d_full": d, "size": size, "premium": prem, "is_multileg": multi, "is_exempt": False,
                    "d_strict": 0 if multi else 1, "lambda": 1.0, "has_iso": True, "proxy_mode": True, "venue_verified": False, "exchange": None, "condition": None,
                    "is_call": right, "delta": delta, "dte": r.get("min_dte"), "oi_t1": r.get("open_interest"),
                    "prior_vol": (r.get("session_volume") or 0) - size,
                    "richness": ((fill - mid) * d) if fill is not None and mid is not None else None})
    return out, lacking
