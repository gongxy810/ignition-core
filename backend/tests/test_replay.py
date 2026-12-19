"""休市回放：窗口判定、回放日选择、流向事件、无标的价成交的 spot 兜底。纯函数 / 内存对象，0 units，不碰 data/。"""
from __future__ import annotations

from datetime import date, datetime

import numpy as np

from app.engine.flow_events import BASIS_EXTREME, flow_events
from app.engine.orderflow import OrderflowEngine, Print
from app.services.replay_service import ReplayService, pick_replay_day, replay_mode, replay_window_closed
from app.timeutil import ET

DAYS = ["2026-12-08", "2026-12-09", "2026-12-10"]


def test_window_closed_only_trading_day_0900_1600():
    assert replay_window_closed(datetime(2026, 12, 11, 9, 0, tzinfo=ET))
    assert replay_window_closed(datetime(2026, 12, 11, 15, 59, tzinfo=ET))
    assert not replay_window_closed(datetime(2026, 12, 11, 8, 59, tzinfo=ET))   # 盘前：回放
    assert not replay_window_closed(datetime(2026, 12, 11, 0, 5, tzinfo=ET))    # 午夜：回放
    assert not replay_window_closed(datetime(2026, 12, 11, 16, 0, tzinfo=ET))   # 收盘后：回放
    assert not replay_window_closed(datetime(2026, 12, 12, 11, 0, tzinfo=ET))   # 周六：回放


def test_pick_replay_day():
    assert pick_replay_day(DAYS + ["2026-12-11"], datetime(2026, 12, 11, 0, 30, tzinfo=ET)) == "2026-12-10"
    assert pick_replay_day(DAYS + ["2026-12-11"], datetime(2026, 12, 11, 17, 0, tzinfo=ET)) == "2026-12-11"
    assert pick_replay_day(DAYS, datetime(2026, 12, 13, 12, 0, tzinfo=ET)) == "2026-12-10"  # 周日
    assert pick_replay_day([], datetime(2026, 12, 11, 0, 30, tzinfo=ET)) is None


def _series(deltas):
    t0 = 1796895060
    cum = np.cumsum(deltas)
    return [{"time": t0 + 60 * i, "hiro_usd": float(c)} for i, c in enumerate(cum)]


def test_flow_events_extreme_is_causal_and_labelled():
    rng = np.random.default_rng(1)
    d = rng.normal(0, 1e5, 200)
    d[150] = 5e6
    ev = flow_events(_series(d))
    ext = [e for e in ev if e["signal"].startswith("FLOW_EXTREME")]
    assert any(e["signal"] == "FLOW_EXTREME_UP" and e["time"] == 1796895060 + 150 * 60 for e in ext)
    assert all(e["basis"] == BASIS_EXTREME for e in ext)
    # 前 MIN_SAMPLES 分钟样本不足：即便很大也不判
    d2 = d.copy()
    d2[5] = 9e9
    assert not any(e["time"] == 1796895060 + 5 * 60 for e in flow_events(_series(d2)))


def test_later_larger_extreme_does_not_replace_confirmed_event():
    series = _series([0, 1, -1] * 13 + [10, 20])
    before = [e for e in flow_events(series[:-1]) if e["signal"] == "FLOW_EXTREME_UP"]
    after = [e for e in flow_events(series) if e["signal"] == "FLOW_EXTREME_UP"]
    assert len(before) == 1
    assert after == before


def test_flow_events_turn():
    d = np.r_[np.full(60, 1e5), np.full(60, -1e5), np.full(60, 1e5)] + np.random.default_rng(2).normal(0, 1e4, 180)
    turns = [e["signal"] for e in flow_events(_series(d)) if e["signal"].startswith("FLOW_TURN")]
    assert turns == ["FLOW_TURN_DOWN", "FLOW_TURN_UP"]


def test_flow_events_empty():
    assert flow_events([]) == []


def test_spot_lookup_fills_missing_underlying():
    ts = datetime(2026, 12, 10, 10, 0, 5, tzinfo=ET)
    p = Print(uid="a", ticker="SPX", contract="SPXW261210C07050000", expiry=date(2026, 12, 10), is_call=True,
              strike=7050.0, price=10.0, size=5, bid=9.9, ask=10.0, spot=None, iv=0.2, ts=ts)
    bare = OrderflowEngine()
    bare.ingest(p)
    assert bare.snapshot("SPX")["hiro"]["total_usd"] == 0  # 无标的价：算不出 Δ，不计入
    eng = OrderflowEngine(spot_lookup=lambda t, _ts: 7045.0)
    eng.ingest(p)
    snap = eng.snapshot("SPX")
    assert snap["hiro"]["total_usd"] > 0 and snap["counts"]["spot_from_lookup"] == 1


def test_premarket_standby_until_first_live_push(settings):
    """不再 09:00 硬清屏：盘前 premarket_standby 继续回放；09:30 后首笔实盘推送到达才切换。"""
    now = {"t": datetime(2026, 12, 11, 9, 22, tzinfo=ET)}
    rp = ReplayService(settings, None, None, now_fn=lambda: now["t"])
    rp.day, rp.data = "2026-12-10", {"SPY": {"asof": "x"}}
    assert rp.active() and rp.get("SPY") and rp.meta("SPY")["mode"] == "premarket_standby"
    assert "盘前待开盘" in rp.meta("SPY")["note"]
    rp.mark_live(datetime(2026, 12, 11, 9, 25, tzinfo=ET))            # 盘前零星推送：不切换
    assert rp.active()
    now["t"] = datetime(2026, 12, 11, 9, 31, tzinfo=ET)
    assert rp.active() and rp.meta("SPY")["mode"] == "replay"           # 开盘后首笔未到：仍显示上日快照
    rp.mark_live(datetime(2026, 12, 11, 9, 30, 2, tzinfo=ET))
    assert not rp.active() and rp.get("SPY") is None
    assert replay_mode(datetime(2026, 12, 12, 11, 0, tzinfo=ET)) == "replay"   # 周六
