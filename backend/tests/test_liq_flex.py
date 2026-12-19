"""0DTE Liq/Flex（2.txt 验收 5 条）。合成 Forward-BS 链，不碰 data/。"""
import math
from datetime import datetime

import pytest

from app.engine.liq_flex import (LiqFlexEngine, _b76, compute_frame, evaluate_microstructure_resonance, secs_to_close,
                                 chain_size_backed, parity_forward)
from app.timeutil import ET

ATM = 0.15


def ts_at(h, m, s=0):
    return datetime(2026, 12, 15, h, m, s, tzinfo=ET).timestamp()


def make_frame(ts, spot, *, a_c=0.05, a_p=0.05, call_sp=0.10, put_sp=0.10, sized=False, spot_off=0.0, put_sz=10, call_sz=10):
    tau = max(15.0, secs_to_close(ts))
    sqt = math.sqrt(tau / (365 * 86400.0))
    F = spot + spot_off
    cons = []
    for K in range(int(spot) - 60, int(spot) + 61):
        z = (K - F) / (ATM * F * sqt)
        iv = ATM * (1 + a_c * max(z, 0) ** 2 + a_p * max(-z, 0) ** 2)
        for right in ("C", "P"):
            px, _, _ = _b76(F, K, iv, sqt, right == "C")
            sp = call_sp if right == "C" else put_sp
            if px < 0.12:
                continue
            c = {"right": right, "strike": float(K), "bid": max(px - sp / 2, 0.01), "ask": px + sp / 2}
            if sized:
                c["bid_size"] = c["ask_size"] = call_sz if right == "C" else put_sz
            cons.append(c)
    return {"ts": ts, "spot": spot, "contracts": cons}


def test_parity_forward_rejects_stale_open_spot():
    f = make_frame(ts_at(9, 40), 7000.0, spot_off=80.0)        # Forward 与 Spot 相差 80pt > max(25, 1%×Spot=70)
    assert compute_frame(f)["available"] is False
    assert "未同步" in compute_frame(f)["detail"]
    F, ok, _ = parity_forward(make_frame(ts_at(10, 0), 7000.0)["contracts"], 7000.0)
    assert ok and abs(F - 7000.0) < 0.5


def run(engine, start, n, spot_fn, **kw):
    sigs = []
    for i in range(n):
        t = start + 5 * i
        sigs += engine.feed(make_frame(t, spot_fn(i), **(kw(i) if callable(kw) else kw)))
    return sigs


def test_size_backed_false_put_spike_only_vacuum_watch():
    eng = LiqFlexEngine()
    t0 = ts_at(11, 0)
    sig = run(eng, t0, 45, lambda i: 7000.0)                            # 基线（无 L1 量）
    sig = run(eng, t0 + 225, 6, lambda i: 7000.0, put_sp=0.60)        # Put 点差 6×
    names = {s["name"] for s in eng.signals}
    assert "put_liq_vacuum_watch" in names and "put_liq_repel" not in names
    assert not eng.latest["size_backed"]


def test_size_backed_true_allows_put_liq_repel():
    eng = LiqFlexEngine()
    t0 = ts_at(11, 0)
    run(eng, t0, 45, lambda i: 7000.0, sized=True)
    run(eng, t0 + 225, 6, lambda i: 7000.0, sized=True, put_sp=0.60)
    names = {s["name"] for s in eng.signals}
    assert eng.latest["size_backed"] and "put_liq_repel" in names and "put_liq_vacuum_watch" not in names


def test_bilateral_shock_masks_one_sided_signals():
    eng = LiqFlexEngine()
    t0 = ts_at(11, 0)
    run(eng, t0, 45, lambda i: 7000.0)
    run(eng, t0 + 225, 6, lambda i: 7000.0, put_sp=0.60, call_sp=0.55)   # 双边同时放宽
    assert eng.latest["is_bilateral_shock"] is True
    assert not [s for s in eng.signals if "liq" in s["name"]]


def rich_calls_scenario(start, n, rich_from):
    """尾盘：现货缓涨 ≥6pt，Call 翼从 rich_from 帧起变贵。"""
    eng = LiqFlexEngine()
    for i in range(n):
        t = start + 5 * i
        spot = 7000.0 + 24.0 * i / n
        a_c = 0.05 if i < rich_from else 0.08
        eng.feed(make_frame(t, spot, a_c=a_c))
    return eng


def test_late_rich_calls_top_fires_once_with_cooldown_and_hysteresis():
    start = ts_at(15, 0)
    n = 480                                                               # 15:00 → 15:40
    eng = rich_calls_scenario(start, n, rich_from=300)                    # 15:25 起 Call 偏贵
    hits = [s for s in eng.signals if s["name"] == "late_rich_calls_top"]
    assert len(hits) == 1 and hits[0]["direction"] == "BEAR" and hits[0]["bs_cp_z60"] >= 1.5   # 持续满足也只触发一次（armed + 冷却）
    assert secs_to_close(hits[0]["ts"]) <= 35 * 60


def test_last_45_seconds_silent():
    start = ts_at(15, 20)
    n = int((ts_at(15, 59, 58) - start) / 5)
    eng = rich_calls_scenario(start, n, rich_from=int((ts_at(15, 59, 20) - start) / 5))   # 条件到 15:59:20 才成立
    assert eng.signals == [] or all(secs_to_close(s["ts"]) >= 45 for s in eng.signals)
    assert not [s for s in eng.signals if s["ts"] >= ts_at(15, 59, 15)]


def test_gap_guard_and_low_frequency_adaptation():
    eng = LiqFlexEngine()
    t0 = ts_at(11, 0)
    run(eng, t0, 40, lambda i: 7000.0)
    assert eng.gap_limit() == 90.0 and eng.low_freq() is False
    slow = LiqFlexEngine()
    for i in range(15):                                                    # 60s 刷新：低频采样
        slow.feed(make_frame(t0 + 60 * i, 7000.0))
    # 审计 P0-1：低频不得放宽硬断档阈值（旧实现为 max(90, 2.5×中位) = 150s）
    assert slow.low_freq() is True and slow.gap_limit() == pytest.approx(90.0)


def test_resonance_query():
    eng = LiqFlexEngine()
    eng.signals.append({"name": "late_put_exhaustion_bull", "direction": "BULL", "ts": 1000.0})
    eng._states.append((1290.0, 1.7))                                   # 因果状态：拥挤度取 ts <= at_utc 的帧
    r = evaluate_microstructure_resonance(eng, 1300.0, "up")
    assert r["alignment"] == "aligned" and r["flex_crowded"] is True
    assert evaluate_microstructure_resonance(eng, 1300.0, "down")["alignment"] == "opposed"
    assert evaluate_microstructure_resonance(eng, 2000.0, "up")["alignment"] == "neutral"   # 超过 600s


def test_chain_size_backed_guard():
    import numpy as np
    from app.engine.exposures import Chain
    from datetime import date
    n = 9
    base = dict(strike=np.arange(n) + 100.0, is_call=np.array([True] * n), expiry=[date(2026, 12, 15)] * n,
                iv=np.full(n, .2), oi=np.ones(n), volume=np.ones(n), bid=np.ones(n), ask=np.ones(n) * 1.1)
    assert chain_size_backed(Chain(**base))["size_backed"] is False
    sz = np.full(n, np.nan); sz[:2] = 5
    assert chain_size_backed(Chain(**base, bid_sz=sz.copy(), ask_sz=sz.copy()))["size_backed"] is False     # 2 < max(2, 9//3=3)
    sz[:3] = 5
    assert chain_size_backed(Chain(**base, bid_sz=sz.copy(), ask_sz=sz.copy()))["size_backed"] is True


def test_latest_safe_before_any_frame():
    """休市重启后、还没喂过行情：latest 为空字典，共振查询与 reset 后都不抛 AttributeError（SPY 补算曾因此反复失败）。"""
    eng = LiqFlexEngine("SPY")
    assert eng.latest == {}
    r = evaluate_microstructure_resonance(eng, 1300.0, "up")
    assert r == {"alignment": "neutral", "flex_crowded": False, "iv_crush_tailwind": False}
    eng.latest = {"bs_cp_z60": 2.0}
    eng.reset()
    assert eng.latest == {} and evaluate_microstructure_resonance(eng, 1.0, "down")["flex_crowded"] is False
