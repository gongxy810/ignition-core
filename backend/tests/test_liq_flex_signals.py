"""Liq/Flex 信号 2–6 + 第 8 条 txn 二分支：正例 / 冷却 / 滞回重置。直接向 engine.points 注入合成指标点，不碰 data/。"""
from datetime import datetime

import pytest

from app.engine.liq_flex import SIGNAL_META, TXN_PENDING_S, LiqFlexEngine
from app.timeutil import ET


def T(h, m, s=0):
    return datetime(2026, 12, 15, h, m, s, tzinfo=ET).timestamp()


def pt(ts, spot, **kw):
    p = {"ts": ts, "spot": spot, "atm_iv": 0.15, "rr25": 0.0, "put_flex_15d": 1.0, "call_flex_15d": 1.0, "bs_cp_z60": 0.0,
         "bs_cp_exc": 0.0, "size_backed": False, "is_bilateral_shock": False, "res_atm_z": None, "res_rr25_z": None,
         "available": True}
    p.update(kw)
    return p


def build(t_end, back, fn):
    """每 5 s 一个点，覆盖 [t_end-back, t_end]；fn(o) → 该点（o = 距 t_end 的秒数）字段 dict 且必含 spot。"""
    eng = LiqFlexEngine("SPX")
    o = back
    while o >= 0:
        d = dict(fn(o)); spot = d.pop("spot")
        eng.points.append(pt(t_end - o, spot, **d))
        o -= 5
    return eng, eng.points[-1]


# ---- 各信号场景：返回 (engine, 触发点 m, 重置动作 reset(eng, m)) ----
def scen_overtake():                                                    # 2 late_put_flex_overtake_bear（尾盘）
    te = T(15, 30)
    def f(o):
        d = {"spot": 7000.0 if o >= 900 else 7000.0 + 10.0 * (900 - o) / 900}
        d.update(put_flex_15d=1.0, call_flex_15d=1.03)
        if o == 0:
            d.update(put_flex_15d=1.04, call_flex_15d=1.01, spot=7010.0)
        return d
    eng, m = build(te, 1800, f)
    return eng, m, lambda e, mm: mm.update(put_flex_15d=1.0, call_flex_15d=1.03)


def scen_vol_crush():                                                   # 3 vol_crush_turn_confirm
    te = T(11, 0)
    def f(o):
        spot = 7010.0 if o >= 240 else 7006.0 if o >= 180 else 7000.0 if o >= 60 else 7000.5
        iv = 0.150 if o >= 180 else 0.158
        d = {"spot": spot, "atm_iv": iv, "rr25": -0.02}
        if o == 0:
            d.update(spot=7001.0, atm_iv=0.154, rr25=-0.002, res_rr25_z=1.0)
        return d
    eng, m = build(te, 1800, f)
    return eng, m, lambda e, mm: mm.update(spot=7009.0)               # pos30 > 0.5 → 重置


def scen_put_exhaustion():                                              # 4 late_put_exhaustion_bull（尾盘）
    te = T(15, 40)
    def f(o):
        d = {"spot": 7012.0 if o >= 900 else 7000.0, "bs_cp_z60": 0.0, "bs_cp_exc": 0.0, "put_flex_15d": 1.0}
        if o == 300:
            d.update(bs_cp_z60=-2.0, bs_cp_exc=-0.03, put_flex_15d=1.10)
        if o == 0:
            d.update(spot=7001.0, bs_cp_z60=-1.0, bs_cp_exc=-0.01, put_flex_15d=1.05, res_rr25_z=1.2)
        return d
    eng, m = build(te, 1800, f)
    return eng, m, lambda e, mm: mm.update(bs_cp_z60=0.0)             # z > -0.5 → 重置


def scen_floor_accum():                                                 # 5 rich_puts_floor_accum_bull
    te = T(13, 0)
    def f(o):
        # 低位区两次触底：首次 o∈[1700,1200)，离开到 7010（≥ 60s），再次回到 7000（审计 P0-5：连续停留不算重测）
        spot = 7012.0 if o >= 1700 else 7000.0 if o >= 1200 else 7010.0 if o >= 1000 else 7000.0
        d = {"spot": spot, "put_flex_15d": 1.15, "call_flex_15d": 0.95,
             "atm_iv": 0.160 if o >= 600 else 0.158}
        if o == 0:
            d.update(spot=7004.0, atm_iv=0.150)
        return d
    eng, m = build(te, 1800, f)
    def reset(e, mm):
        for p in e.points:
            p["put_flex_15d"] = 1.0
    return eng, m, reset


def scen_price_vol_resid():                                             # 6 spot_up_vol_up_resid
    te = T(12, 0)
    def f(o):
        d = {"spot": 7000.0 if o >= 240 else 7003.0 if o >= 120 else 7008.0 if o >= 60 else 7008.0, "bs_cp_z60": 0.5}
        if o == 0:
            d.update(spot=7007.0, res_atm_z=1.5, res_rr25_z=-1.0)
        return d
    eng, m = build(te, 1800, f)
    return eng, m, lambda e, mm: mm.update(spot=7001.0)               # pos30 < 0.5 → 重置


CASES = {
    "late_put_flex_overtake_bear": scen_overtake, "vol_crush_turn_confirm": scen_vol_crush,
    "late_put_exhaustion_bull": scen_put_exhaustion, "rich_puts_floor_accum_bull": scen_floor_accum,
    "spot_up_vol_up_resid": scen_price_vol_resid,
}


BREAK = {
    "late_put_flex_overtake_bear": {"put_flex_15d": 1.0}, "vol_crush_turn_confirm": {"res_rr25_z": 0.1},
    "late_put_exhaustion_bull": {"res_rr25_z": 0.2}, "rich_puts_floor_accum_bull": {"atm_iv": 0.159},
    "spot_up_vol_up_resid": {"res_atm_z": 0.5},
}


BREAK = {
    "late_put_flex_overtake_bear": {"put_flex_15d": 1.0}, "vol_crush_turn_confirm": {"res_rr25_z": 0.1},
    "late_put_exhaustion_bull": {"res_rr25_z": 0.2}, "rich_puts_floor_accum_bull": {"atm_iv": 0.159},
    "spot_up_vol_up_resid": {"res_atm_z": 0.5},
}


@pytest.mark.parametrize("name", list(CASES))
def test_positive_fire_meta(name):
    eng, m, _ = CASES[name]()
    fired = eng._signals(m)
    assert [s["name"] for s in fired] == [name]
    s = fired[0]
    assert s["direction"] == SIGNAL_META[name][0] and s["label"] and s["safety"] == "仅观察 · 非建议"


@pytest.mark.parametrize("name", list(CASES))
def test_hysteresis_cooldown_and_rearm(name):
    eng, m, reset = CASES[name]()
    cd = SIGNAL_META[name][1]
    assert [s["name"] for s in eng._signals(m)] == [name]
    assert eng._armed[name] is False
    assert eng._signals(m) == []                                       # 滞回：未重置不再触发
    reset(eng, m)
    assert [s["name"] for s in eng._signals(m) if s["name"] == name] == []   # 重置帧本身不触发
    assert eng._armed[name] is True                                    # 滞回重置成功


@pytest.mark.parametrize("name", list(CASES))
def test_cooldown_blocks_then_releases(name):
    eng, m, _ = CASES[name]()
    cd = SIGNAL_META[name][1]
    assert [s["name"] for s in eng._signals(m)] == [name]
    eng._armed[name] = True                                            # 假设已重置
    assert [s["name"] for s in eng._signals(m)] == []                  # 冷却中
    eng._last[name] -= cd                                              # 冷却期满
    assert [s["name"] for s in eng._signals(m)] == [name]


@pytest.mark.parametrize("name", list(CASES))
def test_silent_and_negative(name):
    eng, m, _ = CASES[name]()
    m2 = dict(m); m2["is_bilateral_shock"] = True
    if name in ("late_put_flex_overtake_bear", "late_put_exhaustion_bull"):
        assert name not in [s["name"] for s in eng._signals(m2)]       # 双边冲击屏蔽
    eng2, m3, _ = CASES[name]()
    m3.update(BREAK[name])                                             # 打破一个必要条件 → 不触发
    assert name not in [s["name"] for s in eng2._signals(m3)]


# ---- 第 8 条：txn 二分支 ----
def txn_engine(t0, side="call"):
    key = "txn_call" if side == "call" else "txn_put"
    eng, m = build(t0, 1800, lambda o: {"spot": 7000.0, "atm_iv": 0.150})
    spike = dict(pt(t0 + 5, 7000.0, atm_iv=0.150), **{key: {"txn_flex": 2.5, "iv_excess": 0.05, "premium_usd": 50_000.0}})
    eng.points.append(spike)
    return eng, spike, key


def advance(eng, ts, **kw):
    m = pt(ts, 7000.0, **kw)
    eng.points.append(m)
    return eng._signals(m)


def test_txn_call_exhaustion_branch_b():
    t0 = T(11, 0)
    eng, spike, _ = txn_engine(t0, "call")
    assert eng._signals(spike) == [] and len(eng._pending) == 1        # 尖峰进入 pending
    t_exp = spike["ts"] + TXN_PENDING_S
    sigs = advance(eng, t_exp, atm_iv=0.1465, bs_cp_z60=2.0)           # 未重定价 + 极值区 + IV 回落 -2.3%
    assert [s["name"] for s in sigs] == ["txn_call_exhaustion"] and sigs[0]["label"] == "C▼Calls竭" and sigs[0]["direction"] == "BEAR"
    assert eng._pending == []


def test_txn_put_exhaustion_branch_b_mirror():
    t0 = T(11, 0)
    eng, spike, _ = txn_engine(t0, "put")
    eng._signals(spike)
    sigs = advance(eng, spike["ts"] + TXN_PENDING_S, atm_iv=0.1465, bs_cp_z60=-2.0)
    assert [s["name"] for s in sigs] == ["txn_put_exhaustion"] and sigs[0]["direction"] == "BULL"


@pytest.mark.parametrize("kw", [dict(atm_iv=0.1495, bs_cp_z60=2.0),       # IV 回落不足 -2%
                                dict(atm_iv=0.1465, bs_cp_z60=0.5)])      # 不在极值区
def test_txn_exhaustion_requires_both_conditions(kw):
    eng, spike, _ = txn_engine(T(11, 0), "call")
    eng._signals(spike)
    assert advance(eng, spike["ts"] + TXN_PENDING_S, **kw) == [] and eng._pending == []


def test_txn_branch_a_reprice_cancels_exhaustion():
    eng, spike, _ = txn_engine(T(11, 0), "call")
    eng._signals(spike)
    sigs = advance(eng, spike["ts"] + 30, call_flex_15d=1.08, atm_iv=0.1465, bs_cp_z60=2.0)   # 同侧 Flex 抬升 >= 0.06
    assert [s["name"] for s in sigs] == ["mm_skew_reprice_bear"]
    assert advance(eng, spike["ts"] + TXN_PENDING_S, atm_iv=0.1465, bs_cp_z60=2.0) == []      # 已重定价 → 不再给竭尽


def test_txn_opposite_liquidity_pullout_counts_as_reprice():
    eng, spike, _ = txn_engine(T(11, 0), "put")
    spike["otm_call_liq"] = 1.0
    eng._signals(spike)
    sigs = advance(eng, spike["ts"] + 20, otm_call_liq=1.3)             # 对侧（Call）流动性抽离 >= 1.20x
    assert [s["name"] for s in sigs] == ["mm_skew_reprice_bull"]


def test_txn_threshold_and_cooldown():
    t0 = T(11, 0)
    eng, spike, key = txn_engine(t0, "call")
    small = dict(spike); small[key] = {"txn_flex": 2.5, "iv_excess": 0.05, "premium_usd": 5_000.0}    # 权利金 < $20k
    eng._signals(small)
    assert eng._pending == []
    eng._signals(spike)
    assert len(eng._pending) == 1
    sigs = advance(eng, spike["ts"] + TXN_PENDING_S, atm_iv=0.1465, bs_cp_z60=2.0)
    assert sigs and eng._last["txn_call_exhaustion"] == spike["ts"] + TXN_PENDING_S
    # 冷却：再来一轮尖峰 + 到期，600s 内不再触发
    eng._armed["txn_call_exhaustion"] = True
    spike2 = dict(pt(spike["ts"] + 70, 7000.0, atm_iv=0.150), **{key: spike[key]})
    eng.points.append(spike2); eng._signals(spike2)
    assert advance(eng, spike2["ts"] + TXN_PENDING_S, atm_iv=0.1465, bs_cp_z60=2.0) == []
