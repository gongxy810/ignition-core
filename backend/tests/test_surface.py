"""规格 3.1 / 3.2 曲面（docs/specs/module3-5-surface-signals.md §1–§2）。纯内存，0 units。"""
from __future__ import annotations

from datetime import date, datetime

import numpy as np
import pytest

from app.engine import surface as sf
from app.engine.clock import tau_years
from app.timeutil import ET
from tests.synth import Q, R, S0, make_chain, true_params

NOW = datetime(2026, 12, 10, 11, 0, tzinfo=ET)  # 周四
EXPS = [date(2026, 12, 10), date(2026, 12, 11), date(2026, 12, 18), date(2027, 1, 15), date(2027, 2, 19),
        date(2027, 3, 19)]


def test_tau_clock_0dte_and_cross_day():
    assert sf.tau_surface(date(2026, 12, 10), NOW) == tau_years(date(2026, 12, 10), NOW)  # 图 124 = D12
    # 周五：M_tot = 11:00→16:15 的 315 + 405 = 720；N_on = 1
    assert sf.tau_surface(date(2026, 12, 11), NOW) == pytest.approx((0.6 * 720 / 405 + 0.4 * 1) / 252)
    # 下周一：跨周末只算 1 个隔夜（中间交易日 12-11、12-14 → N_on = 2）
    assert sf.overnights(date(2026, 12, 14), NOW) == 2
    # 完整一个交易日 + 一个隔夜 = 1/252
    pre = datetime(2026, 12, 10, 16, 30, tzinfo=ET)
    assert sf.tau_surface(date(2026, 12, 11), pre) == pytest.approx(1 / 252)


def test_iv_inversion_roundtrip():
    for call in (True, False):
        for K in (650.0, 700.0, 760.0):
            px = float(sf.b76_price(705.0, K, 0.05, 0.22, call, R))
            assert sf.implied_vol_b76(px, 705.0, K, 0.05, call, R) == pytest.approx(0.22, abs=1e-8)
    assert np.isnan(sf.implied_vol_b76(0.0, 705.0, 650.0, 0.05, True, R))  # 低于内在价值


def test_implied_forward_and_q_htb_exact():
    ch, truth = make_chain(NOW, [date(2027, 1, 15)])
    sl = sf.build_slice(ch, date(2027, 1, 15), S0, NOW, R)
    fw = sl["forward"]
    assert sl["status"] == "ok" and fw["pairs"] >= 3
    assert fw["F"] == pytest.approx(truth[date(2027, 1, 15)]["F"], rel=1e-10)  # 图 41：中间价无误差 → F 精确
    assert fw["q_htb"] == pytest.approx(Q, abs=1e-8)
    assert fw["r2"] == pytest.approx(1.0, abs=1e-9)
    # 只用 OTM：K<F 为 Put，K>F 为 Call
    for p in zip(sl["strike"], sl["src"]):
        if p[1] == "put":
            assert p[0] < fw["F"]
        elif p[1] == "call":
            assert p[0] > fw["F"]


def test_forward_insufficient_pairs():
    ch, _ = make_chain(NOW, [date(2027, 1, 15)], strikes=[600.0, 700.0, 800.0])
    sl = sf.build_slice(ch, date(2027, 1, 15), S0, NOW, R)
    assert sl["status"] == "insufficient_sample" and sl["forward"]["status"] == "insufficient_sample"


def test_wide_spread_filter():
    ch, _ = make_chain(NOW, [date(2027, 1, 15)], half_spread=5.0)
    sl = sf.build_slice(ch, date(2027, 1, 15), S0, NOW, R)
    assert sl["dropped"]["bid0_or_wide"] > 0  # 图 95：(A−B)/M > 0.80 剔除


def test_essvi_recovers_truth_and_constraints():
    ch, truth = make_chain(NOW, EXPS)
    out = sf.compute_surface(ch, S0, NOW, r=R)
    assert out["status"] == "ok"
    good = [s for s in out["slices"] if s["status"] == "ok"]
    assert len(good) == len(EXPS)
    prev = None
    for s in good:
        p, tr = s["essvi"], truth[date.fromisoformat(s["expiry"])]
        assert sf.sigma_atm(p) == pytest.approx(sf.sigma_atm(tr), abs=2e-4)
        assert s["rmse_iv"] < 2e-4 and p["rho"] == pytest.approx(tr["rho"], abs=2e-3)
        # 图 360 蝴蝶约束
        assert p["psi"] <= 4 / (1 + abs(p["rho"])) + 1e-6
        if prev is not None:  # 图 369 日历约束
            assert p["theta"] >= prev["theta"] - 1e-9 and p["psi"] >= prev["psi"] - 1e-9
            assert abs(p["rho"] * p["psi"] - prev["rho"] * prev["psi"]) <= p["psi"] - prev["psi"] + 1e-6
        prev = p
    s = next(x for x in good if x["expiry"] == "2027-01-15")
    tr_sk = sf.skew_metrics({**truth[date(2027, 1, 15)]})
    assert s["skew"]["rr25"] < 0  # 图 323：指数常态 RR25 < 0
    assert s["skew"]["rr25"] == pytest.approx(tr_sk["rr25"], abs=3e-3)
    assert s["skew"]["bf25"] == pytest.approx(tr_sk["bf25"], abs=3e-3)
    # 期限结构 / Forward IV / Contango
    assert out["term"]["atm_30d"] is not None and out["term"]["atm_60d"] is not None
    assert out["term"]["contango_60_30"] == pytest.approx(out["term"]["atm_60d"] - out["term"]["atm_30d"])
    assert all(f["status"] == "ok" for f in out["forward_iv"])
    assert out["events"]["status"] == "unavailable"


def test_fixed_delta_fixed_point():
    p = true_params(0.1)
    for d in (0.10, 0.25, 0.40, -0.10, -0.25, -0.40):
        k = sf.k_for_delta(p, d)
        w = float(sf.essvi_w(k, p["theta"], p["rho"], p["psi"]))
        assert sf.fwd_delta(k, w, d > 0) == pytest.approx(d, abs=1e-9)  # 图 267


def test_skew_formulas_by_hand():
    p = true_params(0.1)
    m = sf.skew_metrics(p)
    atm = sf.sigma_atm(p)
    c25, p25 = sf.sigma_delta(p, 0.25), sf.sigma_delta(p, -0.25)
    c15, p15 = sf.sigma_delta(p, 0.15), sf.sigma_delta(p, -0.15)
    assert m["rr25"] == pytest.approx(c25 - p25)                       # 图 331
    assert m["bf25"] == pytest.approx((c25 + p25) / 2 - atm)
    assert m["tilt_call_quote"] == pytest.approx((c15 - atm) / atm)    # 图 330
    assert m["tilt_put_quote"] == pytest.approx(-(p15 - atm) / atm)
    assert m["flex"] == pytest.approx(0.5 * ((c15 + p15) / (2 * atm) + (c25 + p25) / (2 * atm) - 2) * 100)  # 图 304
    assert [g["label"] for g in m["grid"]][4] == "ATM" and len(m["grid"]) == 9
    assert m["richness"]["status"] == "unavailable"


def test_fixed_moneyness_total_variance_and_forward_delta():
    near = {"tau": .04, "theta": .0016, "rho": -.9, "psi": .05}
    far = {"tau": .10, "theta": .00625, "rho": .2, "psi": .12}
    tau = .07
    p = sf.interp_total_variance([near, far], tau)
    assert sf.sigma_atm(p) == pytest.approx(np.sqrt((.0016 + .00625) / (2 * tau)))
    assert sf.sigma_at(p, .10) == pytest.approx(.292613421272348, abs=1e-12, rel=0)
    for delta in (-.25, .25):
        k = sf.k_for_delta(p, delta)
        assert sf.fwd_delta(k, sf.total_variance(p, k), delta > 0) == pytest.approx(delta)
    m = sf.skew_metrics(p)
    norm = sf.normalized_skew(m)
    assert m["rr25"] == pytest.approx(m["iv_25c"] - m["iv_25p"])
    assert norm["nrr"] == pytest.approx(-m["rr25"] / m["atm_iv"])
    assert norm["nbf"] == pytest.approx(m["bf25"] / m["atm_iv"])
    assert sf.normalized_skew({**m, "atm_iv": 0}) == {"nrr": None, "nbf": None}
    assert sf.interp_total_variance([near, far], .02) is None
    assert sf.interp_total_variance([near, {**far, "success": False}], tau) is None
    assert sf.interp_total_variance([near], near["tau"]) == near


def test_interp_forward_event_shear_liquidity():
    a, b = true_params(0.1), true_params(0.3)
    lam = 0.25
    p = sf.interp_params([a, b], 0.15)
    assert p["theta"] == pytest.approx(0.75 * a["theta"] + 0.25 * b["theta"])  # 图 358
    ps = 0.75 * a["psi"] + lam * b["psi"]
    assert p["rho"] == pytest.approx((0.75 * a["rho"] * a["psi"] + lam * b["rho"] * b["psi"]) / ps)
    assert sf.interp_params([a, b], 0.5) is None  # 不外推
    assert sf.forward_iv(0.2, 0.1, 0.25, 0.3) == pytest.approx(np.sqrt((0.25 ** 2 * 0.3 - 0.2 ** 2 * 0.1) / 0.2))
    assert sf.forward_iv(0.4, 0.1, 0.1, 0.3) is None  # 日历倒挂到方差为负
    ev = sf.event_vol(0.40, 0.25, 10, 1)  # 图 217
    se = np.sqrt((0.16 * 10 - 0.0625 * 9) / 1)
    assert ev["sigma_event"] == pytest.approx(se)
    assert ev["event_straddle_move_pct"] == pytest.approx(np.sqrt(2 / np.pi) * se / np.sqrt(252))
    assert sf.shear(np.array([1.0, 2.0, 3.0]), np.array([0.2, 0.3, 0.2]), 0.2) == pytest.approx(0.1 / 0.2 * 100)
    K = np.array([690.0, 710.0])
    liq = sf.liquidity_score(K, np.array([True, True]), np.array([1.0, 1.0]), np.array([1.2, 1.2]),
                             np.array([50.0, 50.0]), np.array([30.0, 30.0]), 700.0)
    exp = (0.2 / 1.1 * 100) / (np.sqrt(40.0) + 1e-6)  # 图 314
    assert liq["otm_call"] == pytest.approx(exp) and liq["itm_call"] == pytest.approx(exp)
    assert liq["otm_put"] is None
    assert sf.liquidity_score(K, None, None, None, None, None, 700.0)["status"] == "unavailable"


def test_raw_svi_fit_constraint():
    p = true_params(0.1)
    k = np.linspace(-0.2, 0.2, 21)
    w = sf.essvi_w(k, p["theta"], p["rho"], p["psi"])
    fit = sf.fit_raw_svi(k, w, np.ones_like(k))
    assert fit["b"] >= 0 and abs(fit["rho"]) < 1 and fit["sigma"] > 0
    assert fit["a"] + fit["b"] * fit["sigma"] * np.sqrt(1 - fit["rho"] ** 2) >= -1e-10  # 图 352
    assert np.max(np.abs(sf.svi_raw_w(k, fit["a"], fit["b"], fit["rho"], fit["m"], fit["sigma"]) - w)) < 1e-4
