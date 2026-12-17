"""第一步公式修复：sweep_proxy 交易分钟 τ + 代理标记；vanna_local 订单流 Q̂ 与 naive 回退。"""
from datetime import date, datetime, timezone

import numpy as np
import pytest

from app.engine.clock import tau_years
from app.engine.positions import DayPositions, contract_key
from app.engine.sweep_proxy import _bs_delta, sweep_proxy_fills
from app.engine.vanna_local import local_vex_1vol_usd
from app.timeutil import ET
from tests.test_module5 import _vanna_chain


def _row(ts_utc, dte=0):
    return {"contract_symbol": "SPY261215C00700000", "aggregate_id": "a1", "occurred_at": ts_utc, "side": "at_ask",
            "right": "C", "contracts": 500, "premium_usd": 250000, "nbbo_bid_usd": 1.0, "nbbo_ask_usd": 1.2,
            "avg_fill_usd": 1.2, "min_iv_pct": 0.2, "min_strike_usd": 700, "min_dte": dte, "underlying_price_usd": 699,
            "open_interest": 100, "session_volume": 600}


def test_sweep_proxy_uses_trading_minute_tau_and_config_rate():
    # 2026-12-15 15:00 ET = 20:00 UTC：0DTE 剩 75 分钟（SPX 会话 405 → 此处 YEAR_MIN 口径）
    f = sweep_proxy_fills([_row("2026-12-15T20:00:00Z")], r=0.02)[0][0]
    n = datetime(2026, 12, 15, 15, 0, tzinfo=ET)
    tau = tau_years(n.date(), n)
    assert f["delta"] == pytest.approx(_bs_delta(True, 699, 700, 0.2, 0, 0.02, tau=tau))
    old = _bs_delta(True, 699, 700, 0.2, 0, 0.02)           # 旧日历天下限 0.5/365
    assert abs(f["delta"] - old) > 0.01                        # 午后 Δ 偏差被修正


def test_sweep_proxy_marks_proxy_mode_explicitly():
    f = sweep_proxy_fills([_row("2026-12-15T16:00:00Z")])[0][0]
    assert f["proxy_mode"] is True and f["venue_verified"] is False and f["exchange"] is None


def _state_for(chain, day, *, with_base: bool):
    st = DayPositions("SPY", day)
    if with_base:
        for i in range(len(chain)):
            k = contract_key(chain.expiry[i], chain.is_call[i], chain.strike[i])
            st.base[k] = (-0.5 * chain.oi[i], chain.oi[i])      # 前一日收盘估计：做市商净空一半
    return st


def test_vanna_local_orderflow_source_and_fallback():
    now = datetime(2026, 12, 15, 11, 0, tzinfo=ET)
    ch, S = _vanna_chain(), 697.0
    naive = local_vex_1vol_usd(ch, S, now)
    assert naive["source"] == "naive_oi"
    # 无订单流状态 / 无 base → 回退 naive 且数值一致
    fb = local_vex_1vol_usd(ch, S, now, positions=_state_for(ch, now.date(), with_base=False))
    assert fb["source"] == "naive_oi" and fb["value"] == pytest.approx(naive["value"]) and "fallback_reason" in fb
    # 有 base：source=orderflow，Q̂ = 0.5×(−OI)，与 naive 不同
    of = local_vex_1vol_usd(ch, S, now, positions=_state_for(ch, now.date(), with_base=True))
    assert of["source"] == "orderflow" and of["value"] != pytest.approx(naive["value"])


def test_pin_score_fourth_term_and_incomplete_fallback():
    from app.engine import signals as sg
    base = sg.pin_score(0.5, 700.0, 701.0, 5.0, 330)
    assert base["formula_incomplete"] and base["max"] == 80.0 and base["terms"][3] is None
    full = sg.pin_score(0.5, 700.0, 701.0, 5.0, 330, gex_pctl=0.9)
    assert not full["formula_incomplete"] and full["max"] == 100.0
    assert full["score"] == pytest.approx(base["score"] + 0.20 * 100 * 0.9)
    assert sg.pin_score(0.5, 700.0, 701.0, 5.0, 330, gex_pctl=7.0)["terms"][3] == pytest.approx(20.0)   # 分位截断到 1
