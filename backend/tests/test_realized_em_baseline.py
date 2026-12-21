"""规格 3.2 实现波动率 / 4.2 EM / 5.0 基线（docs/specs/module3-5-surface-signals.md §2.1、§3、§4）。纯内存。"""
from __future__ import annotations

import math

import numpy as np
import pytest

from app.engine import baseline as bl
from app.engine import expected_move as emm
from app.engine import realized as rv
from app.engine.greeks import greeks

DAY0 = 1_765_324_800  # 2025-12-10 00:00 作挂钟基准（只用 % 86400）


def _bar(sod_label, o, h, l, c, v=100, day=0):
    return {"time": DAY0 + day * 86400 + sod_label, "open": o, "high": h, "low": l, "close": c, "volume": v}


def _rand_days(n, seed=1):
    rng = np.random.default_rng(seed)
    days, c = [], 100.0
    for i in range(n):
        o = c * math.exp(rng.normal(0, 0.004))
        cl = o * math.exp(rng.normal(0, 0.01))
        h = max(o, cl) * math.exp(abs(rng.normal(0, 0.004)))
        l = min(o, cl) * math.exp(-abs(rng.normal(0, 0.004)))
        days.append({"day": f"d{i:03d}", "open": o, "high": h, "low": l, "close": cl})
        c = cl
    return days


def test_yang_zhang_and_gk_by_hand():
    d = _rand_days(21)
    n = 20
    o = np.array([x["open"] for x in d[1:]]); h = np.array([x["high"] for x in d[1:]])
    l = np.array([x["low"] for x in d[1:]]); c = np.array([x["close"] for x in d[1:]])
    cp = np.array([x["close"] for x in d[:-1]])
    oi, ci, ui, di = np.log(o / cp), np.log(c / o), np.log(h / o), np.log(l / o)
    vo = ((oi - oi.mean()) ** 2).sum() / (n - 1)
    vc = ((ci - ci.mean()) ** 2).sum() / (n - 1)
    vrs = (ui * (ui - ci) + di * (di - ci)).sum() / n
    k = 0.34 / (1.34 + (n + 1) / (n - 1))
    assert rv.yang_zhang(o, h, l, c, cp) == pytest.approx(math.sqrt(252 * (vo + k * vc + (1 - k) * vrs)))  # 图 263
    gk = math.sqrt(252 / n * (0.5 * np.log(h / l) ** 2 - (2 * math.log(2) - 1) * np.log(c / o) ** 2).sum())
    assert rv.garman_klass(o, h, l, c) == pytest.approx(gk)
    cone = rv.cone(d)
    w20 = cone["windows"]["20d"]
    assert w20["yz"] == pytest.approx(rv.yang_zhang(o, h, l, c, cp))
    assert w20["status"] == "insufficient_sample" and w20["samples"] == 1  # 样本 < 252 → 标注
    assert cone["windows"]["90d"]["status"] == "unavailable"


def test_daily_ohlc_rth_only_and_minute_gk():
    bars = [_bar(9 * 3600, 99, 120, 80, 99)]  # 盘前，必须排除
    bars += [_bar(9 * 3600 + 31 * 60 + 60 * i, 100 + i, 101 + i, 99.5 + i, 100.5 + i) for i in range(30)]
    d = rv.daily_ohlc(bars)
    assert d["open"] == 100 and d["high"] == 130 and d["low"] == 99.5 and d["bars"] == 30
    g = rv.minute_gk(bars, 30)
    r = bars[1:]
    exp = math.sqrt(102060 / 30 * sum(0.5 * math.log(b["high"] / b["low"]) ** 2
                                     - (2 * math.log(2) - 1) * math.log(b["close"] / b["open"]) ** 2 for b in r))
    assert g == pytest.approx(exp)
    vw = rv.vwap(r)
    tp = np.array([(b["high"] + b["low"] + b["close"]) / 3 for b in r])
    assert vw["vwap"] == pytest.approx(tp.mean())
    assert rv.vwap([{**b, "volume": None} for b in r])["status"] == "unavailable"  # SPX 无量


def test_realized_5m_continuous_returns_and_jump():
    continuous = rv.realized_5m(100 * np.exp(np.arange(8) * .001), 78)
    assert continuous["jump_share"] == pytest.approx(0)
    assert continuous["rv_5m"] == pytest.approx(math.sqrt(252 * 78) * .001)
    assert continuous["bpv_5m"] == pytest.approx(continuous["rv_5m"] * math.sqrt(math.pi / 2))

    returns = np.array([.001, .025, .001])
    closes = 100 * np.exp(np.r_[0, np.cumsum(returns)])
    regular = rv.realized_5m(closes, 78)
    half = rv.realized_5m(closes, 42)
    assert regular["rv_5m"] > regular["bpv_5m"]
    assert regular["jump_5m"] > 0
    assert regular["jump_share"] == pytest.approx(1 - (regular["bpv_5m"] / regular["rv_5m"])**2)
    for key in ("rv_5m", "bpv_5m", "jump_5m"):
        assert half[key] == pytest.approx(regular[key] * math.sqrt(42 / 78))
    assert half["jump_share"] == pytest.approx(regular["jump_share"])
    assert rv.realized_5m([100, 101], 78) is None
    assert rv.realized_5m([100, 100, 100], 78) == dict.fromkeys(regular, 0.0)


def test_completed_5m_closes_ignores_future_bars_and_does_not_bridge_gaps():
    source = [{"time": i * 300, "close": float(i)} for i in (1, 3, 4, 5, 6, 7)]
    assert rv.completed_5m_closes(source, 0, 1799, 78) == [3, 4, 5]
    assert rv.completed_5m_closes(source, 0, 1800, 78) == [3, 4, 5, 6]
    assert rv.completed_5m_closes(source, 0, 2100, 5) == [3, 4, 5]


def test_em_block_matches_spec_approximations():
    S = F = 700.0
    tau, sig = 1 / 252, 0.18
    b = emm.em_block(S=S, F=F, tau=tau, r=0.0, sig_atm=sig, sig_25c=0.16, sig_25p=0.21)
    assert b["em_1sd"] == pytest.approx(S * sig * math.sqrt(tau))                       # 图 403
    assert b["em_straddle"] == pytest.approx(0.7979 * S * sig * math.sqrt(tau), rel=2e-3)  # 图 410
    assert b["em_1sd"] / b["em_straddle"] == pytest.approx(1.2533, rel=2e-3)
    assert b["rails"]["upper_1sd"] == pytest.approx(F * math.exp(0.16 * math.sqrt(tau)))  # 图 384
    assert b["rails"]["lower_1sd"] == pytest.approx(F * math.exp(-0.21 * math.sqrt(tau)))
    d = emm.discrete_estimates(5.0, 4.0, 2.0, 1.5)
    assert d["x085"] == pytest.approx(0.85 * 9.0) and d["straddle_strangle"] == pytest.approx(4.5 + 1.75)


def test_gtbr_by_hand():
    S, K0, tau, iv_c, iv_p = 700.0, 700.0, 5 / 252, 0.2, 0.3
    out = emm.gtbr(S=S, K0=K0, tau=tau, iv_c=iv_c, iv_p=iv_p, r=0.04, q=0.01, sig_gk_30m=0.15)
    gc = greeks(S, K0, tau, iv_c, True, 0.04, 0.01)
    gp = greeks(S, K0, tau, iv_p, False, 0.04, 0.01)
    gam = float(gc["gamma"] + gp["gamma"])
    th = float(gc["theta"] + gp["theta"])
    dt = 30 / 102060
    ds = math.sqrt(2 * abs(th) * dt / gam)                       # 图 377
    assert out["delta_s_gt"] == pytest.approx(ds)
    assert out["gtbr"] == pytest.approx(S * 0.15 * math.sqrt(dt) / ds)
    assert out["regime"] in ("gamma_scalp", "theta_harvest")
    assert emm.gtbr(S=S, K0=K0, tau=tau, iv_c=iv_c, iv_p=iv_p, r=0.04, q=0.01, sig_gk_30m=None)["status"] == "unavailable"


def test_theta_matches_finite_difference():
    from app.engine.greeks import bsm_price
    for call in (True, False):
        tau, h = 0.1, 1e-6
        fd = -(bsm_price(700, 690, tau + h, 0.2, call, 0.04, 0.01) - bsm_price(700, 690, tau - h, 0.2, call, 0.04, 0.01)) / (2 * h)
        assert float(greeks(700, 690, tau, 0.2, call, 0.04, 0.01)["theta"]) == pytest.approx(float(fd), rel=1e-5)


def test_confluence_band():
    rails = {"upper_1sd": 710.0, "lower_1sd": 690.0}
    c = emm.confluence(rails, 710.5, 680.0)
    assert [x["wall"] for x in c] == ["CW"]                       # |710.5−710|/710 < 0.10%
    assert emm.confluence(rails, 712.0, None) == []


def test_tod_z_and_insufficient():
    hist = [float(i) for i in range(1, 21)]
    z = bl.tod_z(25.0, hist, log_transform=False)                 # 图 390
    med = np.median(hist)
    mad = 1.4826 * np.median(np.abs(np.array(hist) - med)) + 1e-6
    assert z["z"] == pytest.approx((25 - med) / mad)
    zl = bl.tod_z(25.0, hist, log_transform=True)
    yh = np.log(np.array(hist) + 1)
    assert zl["z"] == pytest.approx((math.log(26) - np.median(yh)) / (1.4826 * np.median(np.abs(yh - np.median(yh))) + 1e-6))
    short = bl.tod_z(25.0, hist[:19], log_transform=False)
    assert short["status"] == "insufficient_sample" and short["z"] is None  # 不用 (0,1) 回退
    assert bl.tod_z(None, hist, log_transform=False)["status"] == "unavailable"


def test_bucket_and_minute_index_and_quarantine():
    assert bl.minute_of_day(9 * 3600 + 31 * 60) == 0 and bl.minute_of_day(16 * 3600) == 389
    assert bl.bucket_of(0) == 0 and bl.bucket_of(389) == 77      # 图 396
    assert bl.quarantine(0) and bl.quarantine(4) and not bl.quarantine(5)
    assert bl.quarantine(14, conservative=True) and not bl.quarantine(15, conservative=True)
    assert bl.quarantine(380) and not bl.quarantine(379)          # 15:50 起


def test_noise_area_by_hand():
    prev = []
    for d in range(14):
        o = 100.0
        prev.append([_bar(9 * 3600 + 31 * 60, o, o, o, o * (1 + 0.001 * (d + 1)), day=d),
                     _bar(9 * 3600 + 32 * 60, o, o, o, o * (1 - 0.002), day=d)])
    today = [_bar(9 * 3600 + 31 * 60, 101.0, 101, 101, 101, day=20), _bar(9 * 3600 + 32 * 60, 101, 101, 101, 101, day=20)]
    na = bl.noise_area(today, prev, prev_close=100.5)
    s1 = np.mean([0.001 * (d + 1) for d in range(14)])           # 图 383
    first = na["series"][0]
    assert na["status"] == "ok" and first["sigma_bar"] == pytest.approx(s1)
    assert first["upper"] == pytest.approx(101.0 * (1 + s1))      # 图 393：max(O_t, C_{t−1})
    assert first["lower"] == pytest.approx(100.5 * (1 - s1))      # min(O_t, C_{t−1})
    assert na["series"][1]["sigma_bar"] == pytest.approx(0.002)
    assert bl.noise_area(today, prev[:5], 100.5)["status"] == "insufficient_sample"
    assert bl.noise_area(today, prev, None)["status"] == "unavailable"
