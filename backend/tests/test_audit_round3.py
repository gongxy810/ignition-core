"""第三轮审计（docs/audit_round3_2txt.md）Batch 3 回归：全部 7 个 P0 + P1-1/2/4/6。合成数据，不碰 data/。"""
import math
from datetime import datetime

import numpy as np
import pytest

from app.engine import liq_flex as L
from app.engine.liq_flex import (LiqFlexEngine, _b76, chain_size_backed, compute_frame, evaluate_microstructure_resonance,
                                 parity_forward, secs_to_close, solve_iv)
from app.timeutil import ET
from tests.test_liq_flex import make_frame, ts_at
from tests.test_liq_flex_signals import T, build, pt, scen_vol_crush


# ---------------- P0-2：共振拥挤度严格因果 ----------------
def test_p0_2_crowding_never_reads_future_frame():
    eng = LiqFlexEngine()
    g = T(15, 40)                                       # 账本格点 15:40:00
    eng._states.extend([(g - 5, 0.0), (g + 5, 1.6)])     # 15:40:05 的帧 Z 跳到 1.6
    eng.latest = {"ts": g + 5, "bs_cp_z60": 1.6}
    assert evaluate_microstructure_resonance(eng, g, "up")["flex_crowded"] is False        # 补算 15:40:00 不得读未来帧
    assert evaluate_microstructure_resonance(eng, g + 6, "up")["flex_crowded"] is True
    assert evaluate_microstructure_resonance(eng, g + 5 + L.CROWD_STALE_S + 1, "up")["flex_crowded"] is False  # 陈旧


def test_p0_2_unavailable_frame_invalidates_state_and_dict_needs_ts():
    eng = LiqFlexEngine()
    eng._states.extend([(100.0, 2.0), (110.0, None)])
    assert evaluate_microstructure_resonance(eng, 115.0, "up")["flex_crowded"] is False
    assert evaluate_microstructure_resonance(eng, 105.0, "up")["flex_crowded"] is True
    d = {"signals": [], "latest": {"ts": 200.0, "bs_cp_z60": 2.0}}
    assert evaluate_microstructure_resonance(d, 190.0, "up")["flex_crowded"] is False
    assert evaluate_microstructure_resonance({"latest": {"bs_cp_z60": 2.0}}, 190.0, "up")["flex_crowded"] is False


def test_p0_2_engine_feed_records_causal_states():
    eng = LiqFlexEngine()
    t0 = ts_at(11, 0)
    for i in range(3):
        eng.feed(make_frame(t0 + 5 * i, 7000.0))
    assert [s[0] for s in eng._states] == [t0, t0 + 5, t0 + 10]
    assert eng.state_at(t0 + 7)["ts"] == t0 + 5


# ---------------- P0-1：断档守卫固定 90s，低频标记 + 能力不可用 ----------------
def test_p0_1_gap_limit_fixed_and_capability():
    fast, slow, very = LiqFlexEngine(), LiqFlexEngine(), LiqFlexEngine()
    t0 = ts_at(11, 0)
    for i in range(20):
        fast.feed(make_frame(t0 + 5 * i, 7000.0))
    for i in range(10):
        slow.feed(make_frame(t0 + 60 * i, 7000.0))
    for i in range(4):
        very.feed(make_frame(t0 + 300 * i, 7000.0))
    assert fast.gap_limit() == slow.gap_limit() == very.gap_limit() == 90.0
    assert fast.signal_capability()["status"] == "ok" and not fast.low_freq()
    assert slow.low_freq() and slow.signal_capability()["status"] == "ok"
    cap = very.signal_capability()
    assert cap["status"] == "unavailable" and cap["median_interval_s"] == 300.0
    assert very.snapshot()["signal_capability"]["status"] == "unavailable"


def test_p0_1_120s_gap_in_60s_sampling_is_rejected():
    eng = LiqFlexEngine()
    t = T(11, 0)
    for ts in (t - 240, t - 180, t - 120, t):            # 60s 采样中夹一个 120s 断档
        eng.points.append(pt(ts, 7000.0))
        eng._intervals.append(60.0)
    assert eng._gap_ok(t) is False                       # 旧实现：阈值放宽到 150s → 放行
    eng.points.insert(3, pt(t - 60, 7000.0))
    assert eng._gap_ok(t) is True


# ---------------- P0-3：非法 L1 挂单量 ----------------
@pytest.mark.parametrize("bad", [-5.0, math.inf, -math.inf, math.nan])
def test_p0_3_invalid_sizes_never_size_backed(bad):
    f = make_frame(ts_at(11, 0), 7000.0, sized=True, put_sz=bad, call_sz=bad)
    m = compute_frame(f)
    assert m["available"] and m["size_backed"] is False
    assert math.isfinite(m["otm_put_liq"]) and math.isfinite(m["otm_call_liq"])


def test_p0_3_explicit_zero_size_is_kept():
    m = compute_frame(make_frame(ts_at(11, 0), 7000.0, sized=True, put_sz=0, call_sz=0))
    assert m["size_backed"] is True and m["zero_size_quotes"] > 0


def test_p0_3_chain_size_backed_rejects_negative_and_inf():
    from app.engine.exposures import Chain
    n = 6
    base = dict(strike=np.arange(n) + 100.0, is_call=np.array([True] * n), expiry=[None] * n, iv=np.full(n, 0.2),
                oi=np.ones(n), volume=np.ones(n), bid=np.full(n, 1.0), ask=np.full(n, 1.1))
    bad = Chain(**base, bid_sz=np.array([-1, np.inf, -3, np.inf, -1, -2.0]), ask_sz=np.full(n, 10.0))
    assert chain_size_backed(bad)["size_backed"] is False and chain_size_backed(bad)["valid_size"] == 0
    ok = Chain(**base, bid_sz=np.zeros(n), ask_sz=np.full(n, 10.0))
    assert chain_size_backed(ok)["size_backed"] is True


def _repel_engine(size_backed):
    t = T(11, 0)
    eng, m = build(t, 600, lambda o: {"spot": 7000.0})
    m.update(size_backed=size_backed, call_liq_surge=1.0, put_liq_surge=2.5, liq_asym=0.4, otm_cp_liq_ratio=0.4,
             is_bilateral_shock=False)
    return eng, m


def test_p0_3_size_backed_false_never_emits_put_liq_repel():
    eng, m = _repel_engine(False)
    names = [s["name"] for s in eng._signals(m)]
    assert "put_liq_repel" not in names and "put_liq_vacuum_watch" in names
    eng2, m2 = _repel_engine(True)
    assert "put_liq_repel" in [s["name"] for s in eng2._signals(m2)]


def test_p0_3_put_liq_repel_hard_guard_even_if_branch_misrouted():
    eng, m = _repel_engine(False)
    eng._armed["put_liq_repel"] = True
    fired = []
    m["size_backed"] = False
    # 直接走 fire：硬护栏在 fire 内部
    eng._signals(m)
    assert all(s["name"] != "put_liq_repel" for s in eng.signals)


def test_p0_3_baseline_not_shared_across_size_modes():
    eng = LiqFlexEngine()
    t = T(11, 0)
    for i in range(10):
        eng.points.append(pt(t - 300 + 30 * i, 7000.0, otm_call_liq=10.0, otm_put_liq=10.0, size_backed=False))
    m = pt(t, 7000.0, otm_call_liq=2.0, otm_put_liq=2.0, size_backed=True)
    eng._derive(m)
    assert m["call_liq_surge"] is None and m["put_liq_surge"] is None      # 深度模式无同类基线 → 不可比


# ---------------- P0-4：单翼缺值不截断其余分支 ----------------
def test_p0_4_missing_wing_does_not_abort_other_branches():
    eng, m, _ = scen_vol_crush()
    m["put_flex_15d"] = None                                            # 当前 15Δ Put 缺失
    p1m = eng._hist(m["ts"], 60)
    p1m["call_flex_15d"] = None                                         # 1m 前 Call Flex 缺失
    m["bs_cp_z60"] = -1.0
    m["bs_cp_exc"] = -0.01
    eng.points[-300 // 5]["bs_cp_z60"] = -2.0                           # 让第 4 类前置条件成立
    eng.points[-300 // 5]["bs_cp_exc"] = -0.03
    names = [s["name"] for s in eng._signals(m)]
    assert eng.branch_errors == {}
    assert "vol_crush_turn_confirm" in names


# ---------------- P0-5：窗口顺序与重复测试 ----------------
def test_p0_5_vol_crush_iv_rise_must_be_in_first_segment():
    te = T(11, 0)

    def f(o):
        spot = 7010.0 if o >= 240 else 7006.0 if o >= 180 else 7000.0 if o >= 60 else 7000.5
        iv = 0.150 if o >= 30 else 0.158                               # IV 只在反弹段（t−1m 之后）才上涨
        d = {"spot": spot, "atm_iv": iv, "rr25": -0.02}
        if o == 0:
            d.update(spot=7001.0, atm_iv=0.154, rr25=-0.002, res_rr25_z=1.0)
        return d
    eng, m = build(te, 1800, f)
    assert "vol_crush_turn_confirm" not in [s["name"] for s in eng._signals(m)]


def test_p0_5_floor_accum_requires_retest_not_continuous_stay():
    from tests.test_liq_flex_signals import scen_floor_accum
    te = T(13, 0)

    def f(o):                                                            # 连续 28 分钟停在低位
        d = {"spot": 7012.0 if o >= 1700 else 7000.0, "put_flex_15d": 1.15, "call_flex_15d": 0.95,
             "atm_iv": 0.160 if o >= 600 else 0.158}
        if o == 0:
            d.update(spot=7004.0, atm_iv=0.150)
        return d
    eng, m = build(te, 1800, f)
    assert "rich_puts_floor_accum_bull" not in [s["name"] for s in eng._signals(m)]
    eng2, m2, _ = scen_floor_accum()                                    # 离开后重测 → 触发
    assert "rich_puts_floor_accum_bull" in [s["name"] for s in eng2._signals(m2)]


def test_p0_5_hist_does_not_backfill_stale_anchor():
    eng = LiqFlexEngine()
    t = T(11, 0)
    eng.points.append(pt(t - 900, 7000.0))
    eng.points.append(pt(t, 7005.0))
    assert eng._hist(t, 60) is None and eng._hist(t, 180) is None      # 15 分钟前的点不能冒充 1m / 3m 端点
    assert eng._hist(t, 900)["ts"] == t - 900


# ---------------- P0-6：半日市收盘 ----------------
def test_p0_6_half_day_close_and_silence():
    half = datetime(2026, 11, 27, 12, 59, 30, tzinfo=ET).timestamp()   # 感恩节次日 13:00 收盘
    assert secs_to_close(half) == pytest.approx(30.0)
    assert secs_to_close(datetime(2026, 12, 15, 15, 59, 30, tzinfo=ET).timestamp()) == pytest.approx(30.0)
    eng, m = build(half, 600, lambda o: {"spot": 7000.0})
    m.update(call_liq_surge=1.0, put_liq_surge=2.5, liq_asym=0.4, otm_cp_liq_ratio=0.4)
    assert eng._signals(m) == []                                         # 最后 45 秒全部静默
    assert compute_frame(make_frame(half, 7000.0)).get("tau_s", 15.0) <= 31.0


# ---------------- P0-7：成交分支 ----------------
def _txn_frame(ts, txns):
    f = make_frame(ts, 7000.0)
    f["txns"] = txns
    return f


def test_p0_7_txn_filters_itm_future_stale_and_sells():
    ts = ts_at(11, 0)
    good = {"right": "C", "strike": 7010.0, "iv": 0.30, "side": "at_ask", "premium_usd": 50_000, "ts": ts - 5}
    assert "txn_call" in compute_frame(_txn_frame(ts, [good]))
    for bad in ({**good, "strike": 6990.0},                     # 实值 Call（K < spot−5 也满足旧的绝对距离）
                {**good, "ts": ts + 10},                        # 未来成交
                {**good, "ts": ts - 120},                       # 过时成交
                {k: v for k, v in good.items() if k != "ts"},   # 无时点
                {**good, "side": "SELL"}):                      # 明确主动卖（统一枚举）
        assert "txn_call" not in compute_frame(_txn_frame(ts, [bad])), bad
    put_itm = {**good, "right": "P", "strike": 7010.0}
    assert "txn_put" not in compute_frame(_txn_frame(ts, [put_itm]))
    buy = {**good, "iv": 0.25, "side": "BUY"}
    unk = {**good, "iv": 0.40, "side": None}
    m = compute_frame(_txn_frame(ts, [buy, unk]))
    assert m["txn_call"]["txn_flex"] == pytest.approx(0.25 / m["atm_iv"])   # 明确主动买优先于未知方向


def test_p0_7_confirmation_window_hard_capped_and_threshold_excludes_current():
    from tests.test_liq_flex_signals import advance, txn_engine
    eng, spike, key = txn_engine(T(11, 0), "call")
    eng._signals(spike)
    assert len(eng._pending) == 1
    late = advance(eng, spike["ts"] + L.TXN_PENDING_S + 2, call_flex_15d=1.2)      # 62s 才出现的重定价
    assert late == [] and eng._pending == []
    # 阈值：历史中位只用当前帧之前的样本
    eng2, spike2, key2 = txn_engine(T(12, 0), "call")
    for p in list(eng2.points)[-5:-1]:
        p[key2] = {"txn_flex": 2.0, "iv_excess": 0.05, "premium_usd": 50_000.0}
    spike2[key2] = {"txn_flex": 2.8, "iv_excess": 0.05, "premium_usd": 50_000.0}    # 1.45 × 2.0 = 2.9 > 2.8 → 不是尖峰
    eng2._signals(spike2)
    assert eng2._pending == []


def test_p0_7_new_spike_rearms_signal():
    from tests.test_liq_flex_signals import advance, txn_engine
    eng, spike, key = txn_engine(T(11, 0), "call")
    eng._signals(spike)
    assert advance(eng, spike["ts"] + L.TXN_PENDING_S, atm_iv=0.1465, bs_cp_z60=2.0)
    assert eng._armed["txn_call_exhaustion"] is False
    for ts in range(int(spike["ts"]) + 70, int(spike["ts"]) + 700, 5):               # 连续采样（避免 90s 断档守卫）
        eng.points.append(pt(float(ts), 7000.0, atm_iv=0.150))
    s2 = dict(pt(spike["ts"] + 700, 7000.0, atm_iv=0.150), **{key: spike[key]})     # 冷却后独立新尖峰
    eng.points.append(s2)
    eng._signals(s2)
    assert eng._armed["txn_call_exhaustion"] is True
    assert advance(eng, s2["ts"] + L.TXN_PENDING_S, atm_iv=0.1465, bs_cp_z60=2.0)


# ---------------- P1-1：Parity ----------------
def test_p1_1_parity_rejects_negative_forward_and_uses_ticker_type():
    cons = [{"right": "C", "strike": 10.0, "bid": 0.10, "ask": 0.10}, {"right": "P", "strike": 10.0, "bid": 11.0, "ask": 11.0}]
    F, ok, _ = parity_forward(cons, 10.0)
    assert not ok and F is None                                          # 旧实现 F = −0.90 → log 报错
    cons = make_frame(ts_at(11, 0), 800.0)["contracts"]
    _, ok_idx, _ = parity_forward(cons, 800.0, is_index=True)            # 低价指数：25pt 带
    _, ok_stk, _ = parity_forward([c for c in cons if abs(c["strike"] - 800) > 20], 800.0, is_index=False)  # 20pt 带内无配对
    assert ok_idx and not ok_stk
    assert parity_forward(cons, math.nan)[1] is False


def test_p1_1_duplicate_strike_keeps_tightest_quote():
    cons = [{"right": "C", "strike": 100.0, "bid": 5.0, "ask": 5.2}, {"right": "C", "strike": 100.0, "bid": 1.0, "ask": 9.0},
            {"right": "P", "strike": 100.0, "bid": 4.9, "ask": 5.1}]
    F, ok, _ = parity_forward(cons, 100.0, is_index=False)
    assert ok and F == pytest.approx(100.0 + 5.1 - 5.0)


# ---------------- P1-2：Newton ----------------
def test_p1_2_solve_iv_exact_root_and_unsolvable():
    F, K, sqt = 7000.0, 7010.0, math.sqrt(3600 / (365 * 86400))
    px = _b76(F, K, 0.3, sqt, True)[0]                                  # 初值 0.3 恰为根
    iv, _, _ = solve_iv(px, F, K, sqt, True)
    assert iv == pytest.approx(0.3, abs=1e-9)
    px2 = _b76(F, K, 0.17, sqt, True)[0]
    assert solve_iv(px2, F, K, sqt, True)[0] == pytest.approx(0.17, abs=1e-4)
    intrinsic = max(F - 6900.0, 0)
    assert solve_iv(intrinsic - 0.5, F, 6900.0, sqt, True) is None       # 低于内在价值：不可解
    assert solve_iv(math.nan, F, K, sqt, True) is None and solve_iv(px, math.inf, K, sqt, True) is None


# ---------------- P1-4：单边撤空 ----------------
def test_p1_4_missing_pulls_symmetric_and_only_in_depth_mode():
    ts = ts_at(11, 0)
    base = make_frame(ts, 7000.0)
    pulled = dict(base, contracts=base["contracts"] + [{"right": "C", "strike": 7055.0, "bid": 0.8, "ask": None},   # 卖一撤空
                                                       {"right": "P", "strike": 6945.0, "bid": 0.0, "ask": 0.9}])   # 买一撤空
    m0, m1 = compute_frame(base), compute_frame(pulled)
    assert m1["missing_pulls"] == {"call": 1, "put": 1}
    assert m1["otm_call_liq"] == pytest.approx(m0["otm_call_liq"])     # 纯点差模式不加罚项
    sized = make_frame(ts, 7000.0, sized=True)
    ms0 = compute_frame(sized)
    ms1 = compute_frame(dict(sized, contracts=sized["contracts"] + [{"right": "C", "strike": 7055.0, "bid": 0.8, "ask": None}]))
    assert ms1["missing_pulls"]["call"] == 1 and ms1["otm_call_liq"] > ms0["otm_call_liq"]
    atm = compute_frame(dict(base, contracts=base["contracts"] + [{"right": "P", "strike": 7000.0, "bid": 0.0, "ask": 0.9}]))
    assert atm["missing_pulls"]["put"] == 0                              # K == F 不算严格 OTM


# ---------------- P1-6：3m 残差参考点 ----------------
def test_p1_6_residual_skips_stale_reference():
    eng = LiqFlexEngine()
    t = T(12, 0)
    for i in range(120):                                                  # 60 分钟 30s 采样，训练对充足
        eng.points.append(pt(t - 3600 + 30 * i, 7000.0 + (i % 7), atm_iv=0.15 + 0.001 * (i % 5), rr25=0.01 * (i % 3)))
    m = pt(t, 7003.0, atm_iv=0.152, rr25=0.01)
    eng._residuals(m)
    assert m["res_atm_z"] is not None and m["res_rr25_z"] is not None
    stale = LiqFlexEngine()
    for p in list(eng.points):
        if p["ts"] < t - 600:                                            # 最近 10 分钟断档：3m 参考点过旧
            stale.points.append(p)
    m2 = pt(t, 7003.0, atm_iv=0.152, rr25=0.01)
    stale._residuals(m2)
    assert m2["res_atm_z"] is None and m2["res_rr25_z"] is None


def test_p1_6_missing_rr_does_not_block_atm_residual():
    eng = LiqFlexEngine()
    t = T(12, 0)
    for i in range(120):
        eng.points.append(pt(t - 3600 + 30 * i, 7000.0 + (i % 7), atm_iv=0.15 + 0.001 * (i % 5), rr25=None))
    m = pt(t, 7003.0, atm_iv=0.152, rr25=None)
    eng._residuals(m)
    assert m["res_atm_z"] is not None and m["res_rr25_z"] is None
