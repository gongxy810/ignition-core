"""规格 3.1 / 3.2 实时曲面：时钟与尾盘保护、远期 / 借券率 / 去美式化、无套利、偏斜因子、事件方差、波动率锥与服务接口。
全部用合成链与临时目录，0 units。"""
from __future__ import annotations

import asyncio
import json
import math
import types
from datetime import date, datetime, timedelta

import httpx
import numpy as np
import pandas as pd
import pytest
import uvicorn
from websockets.asyncio.client import connect

from app.engine import realized as rv
from app.engine import surface as sf
from app.engine import vol_surface as vs
from app.main import create_app
from app.timeutil import ET, wall
from tests.synth import Q, R, SIG0, chain_rows, make_chain

NOW = datetime(2026, 12, 10, 11, 0, tzinfo=ET)
EXPS = [date(2026, 12, 10), date(2026, 12, 11), date(2026, 12, 18), date(2027, 1, 8), date(2027, 1, 15), date(2027, 2, 19), date(2027, 4, 30)]
EU = vs.Ctx(american=False, curve=[(0.0, R)])


@pytest.fixture(scope="module")
def cal():
    ch, truth = make_chain(NOW, EXPS, sizes=True)
    return ch, truth, vs.calibrate(ch, 700.0, NOW, EU)


# ---------------- 时钟 ----------------
def test_clock_denominators_and_tail_floor():
    assert vs.tau_0dte(60, 405) == pytest.approx(60 / 102_060)
    assert vs.tau_0dte(60, 390) == pytest.approx(60 / 98_280)
    assert vs.tau_0dte(0.2, 390) == vs.tau_0dte(1, 390) == pytest.approx(1 / 98_280)
    at = lambda h, m: datetime(2026, 12, 10, h, m, tzinfo=ET)  # noqa: E731
    assert vs.today_left(at(15, 30), 390) == 30 and vs.today_left(at(15, 30), 405) == 45
    assert vs.today_left(at(16, 5), 390) == 0 and vs.today_left(at(16, 5), 405) == 10
    half = date(2026, 11, 27)                                                # 感恩节次日半日市
    assert vs.day_minutes(half, 390) == 210 and vs.day_minutes(date(2026, 12, 25), 390) == 0


def test_pm_expiry_uses_actual_close_in_slice():
    late = datetime(2026, 12, 10, 15, 58, tzinfo=ET)
    ctx = vs.Ctx(session=405, american=False, pm_0dte=True)
    ch, _ = make_chain(NOW, [NOW.date()])
    assert vs.build_slice(ch, NOW.date(), 700, late, ctx)["tau"] == pytest.approx(2 / 102060)
    settled = vs.build_slice(ch, NOW.date(), 700, late + timedelta(minutes=2), ctx)
    assert settled["status"] == "unavailable" and settled["tau"] == 0.0


def test_tau_eff_overnight_weight():
    """周四 11:00 → 周五：RTH 300 + 390 分钟，1 个隔夜。"""
    assert vs.tau_eff(date(2026, 12, 11), NOW, 390) == pytest.approx((0.6 * 690 / 390 + 0.4) / 252)
    taus = [vs.tau_eff(e, NOW, 390) for e in EXPS]
    assert taus == sorted(taus) and taus[0] == pytest.approx(300 / 98_280)


def test_tail_guard_lock_and_switch():
    g, d = vs.TailGuard(), date(2026, 12, 10)
    assert g.update(d, 61, 0.15, 0.2) == {"mode": "live", "value": 0.15}
    assert g.update(d, 59, 0.60, 0.2) == {"mode": "locked", "value": 0.15}   # 尾盘飙升不进基准
    assert g.update(date(2026, 12, 11), 30, 0.6, 0.2) == {"mode": "next_expiry", "value": 0.2}  # 当日无有效值
    assert g.update(date(2026, 12, 11), 30, 0.6, None)["value"] is None


# ---------------- 利率、分红、远期 ----------------
def test_curve_and_escrowed_dividends():
    c = vs.parse_curve("30:0.03,90:0.05", 0.04)
    assert vs.rate_at(c, 60) == pytest.approx(0.04) and vs.rate_at(vs.parse_curve("", 0.037), 500) == 0.037
    divs = vs.parse_dividends("ABC:2026-12-20:0.10,ABC:2026-12-22:30:S,ABC:2027-06-01:2")["ABC"]
    e = vs.escrowed_spot(100.0, divs, date(2027, 1, 15), NOW, [(0.0, 0.04)])
    assert e["n_div"] == 1 and e["n_occ_adjusted"] == 1                       # 30% 特别股息：OCC 调整行权价，不扣
    assert e["s_esc"] == pytest.approx(100 - 0.10 * math.exp(-0.04 * 10 / 365))
    small = vs.parse_dividends("ABC:2026-12-22:0.124:S")["ABC"]
    assert vs.escrowed_spot(100.0, small, date(2027, 1, 15), NOW, [(0.0, 0.0)])["s_esc"] == pytest.approx(99.876)


def test_implied_forward_q_and_shrink():
    S, tau, r, q = 100.0, 0.25, 0.04, 0.08
    F = S * math.exp((r - q) * tau)
    K = np.arange(90.0, 111.0, 2.0)
    diff = math.exp(-r * tau) * (F - K)
    mC, mP, sp = 5 + np.maximum(diff, 0), 5 + np.maximum(-diff, 0), np.full(len(K), 0.02)
    f = vs.implied_forward(K, mC, mP, sp, sp, S, S, tau, r)
    assert f["F"] == pytest.approx(F) and f["q_htb"] == pytest.approx(q) and f["r2"] == pytest.approx(1.0) and not f["shrunk"]
    assert f["pairs"] == int((np.abs(np.log(K / S)) <= 0.08).sum()) < len(K)
    two = vs.implied_forward(K[5:7], mC[5:7], mP[5:7], sp[5:7], sp[5:7], S, S, tau, r, 0.02)
    assert two["shrunk"] and two["r2"] is None and two["q_htb"] == pytest.approx(2 / 3 * q + 1 / 3 * 0.02)
    none = vs.implied_forward([], [], [], [], [], S, S, tau, r, 0.02)
    assert none["q_htb"] == 0.02 and none["F"] == pytest.approx(S * math.exp(0.02 * tau))
    assert vs.implied_forward([], [], [], [], [], S, S, tau, r)["status"] == "insufficient_sample"


def test_invalid_forward_and_iv_below_solver_floor():
    ch, _ = make_chain(NOW, [NOW.date()])
    for side, mid in ((ch.is_call, 1.0), (~ch.is_call, 800.0)):
        ch.bid[side], ch.ask[side] = mid - .05, mid + .05
    sl = vs.build_slice(ch, NOW.date(), 700, NOW, EU)
    assert sl["status"] == sl["forward"]["status"] == "invalid_forward"
    assert sl["forward"]["F"] is None
    assert vs.calibrate(ch, 700, NOW, EU)["status"] == "invalid_forward"
    tau = 2 / 98280
    price = 0.5 * sf.b76_price(6000, 6000, tau, vs.IV_LO, True, R)
    assert np.isnan(vs.iv_european([price], 6000, [6000], tau, [True], R)[0])


def test_forward_iv_checks_inputs_before_dividing():
    assert sf.forward_iv(.2, .02, .3, .02) is None
    assert sf.forward_iv(.2, .02, float("nan"), .03) is None
    assert sf.forward_iv(.3, .02, .2, .03) is None
    assert sf.forward_iv(.2, .01, .3, .03) == pytest.approx(math.sqrt(.115))


def test_arbitrage_failure_does_not_publish_fitted_slices(monkeypatch):
    ch, _ = make_chain(NOW, [NOW.date()])
    diag = {"ok": False, "by_expiry": [{"butterfly_min": -.1}]}
    monkeypatch.setattr(vs, "arb_report", lambda *_: diag)
    out = vs.calibrate(ch, 700, NOW, EU)
    assert out["status"] == "unavailable"
    assert out["arb"] == diag and out["slices"] == [] and out["params"] == []


def test_bs2002_against_binomial_tree():
    for b in (-0.02, 0.0, 0.03):
        for T in (0.05, 0.5):
            for v in (0.15, 0.4):
                for c in (True, False):
                    for K in (90.0, 100.0, 110.0):
                        a = float(vs.american_price(100.0, np.array([K]), T, v, np.array([c]), 0.05, b)[0])
                        t = vs.crr_price(100.0, K, T, v, c, 0.05, b, 500)
                        assert a == pytest.approx(t, abs=max(0.04, 0.01 * t)), (b, T, v, c, K)


def test_de_americanize_round_trip():
    S, tau, r, q, sig = 100.0, 0.5, 0.05, 0.02, 0.3
    K = np.array([80.0, 95.0, 100.0, 105.0, 120.0] * 2)
    call = np.array([True] * 5 + [False] * 5)
    V = vs.american_price(S, K, tau, sig, call, r, r - q)
    s, eur, up = vs.de_americanize(V, S, K, tau, call, r, q)
    assert s == pytest.approx(np.full(10, sig), abs=1e-4) and np.all(up >= s - 1e-9)
    assert up[9] - s[9] > 0.003                                              # 深度实值看跌：不去美式化会高估 IV
    assert eur == pytest.approx(sf.b76_price(S * math.exp((r - q) * tau), K, tau, sig, call, r), abs=1e-3)


# ---------------- 曲面 ----------------
def test_quote_filters_and_otm_selection():
    ch, _ = make_chain(NOW, [EXPS[4]])
    i = int(np.flatnonzero((ch.strike == 720) & ch.is_call)[0])
    j = int(np.flatnonzero((ch.strike == 680) & ~ch.is_call)[0])
    w = int(np.flatnonzero((ch.strike == 560) & ch.is_call)[0])
    ch.bid[i] = 0.0
    ch.bid[j], ch.ask[j] = 1.0, 3.0                                          # 相对价差 1.0 > 0.80
    ch.bid[w], ch.ask[w] = 130.0, 130.1                                      # 低于内在价值
    s = vs.build_slice(ch, EXPS[4], 700.0, NOW, EU)
    assert s["status"] == "ok" and not {720.0, 680.0} & set(s["strike"])
    assert s["dropped"]["bid0"] >= 1 and s["dropped"]["wide"] >= 1 and s["dropped"]["below_intrinsic"] >= 1
    for k, src in zip(s["strike"], s["src"]):
        assert src == ("avg" if src == "avg" else "put" if k < s["F"] else "call")
    assert s["src"].count("avg") == 1 and abs(s["strike"][s["src"].index("avg")] - s["F"]) <= 2.5


def test_surface_recovers_truth_and_is_arbitrage_free(cal):
    _, truth, r = cal
    assert r["status"] == "ok" and [s["expiry"] for s in r["slices"]] == [e.isoformat() for e in EXPS] and r["arb"]["ok"]
    for s, e in zip(r["slices"], EXPS):
        assert s["skew"]["atm_iv"] == pytest.approx(SIG0, abs=0.002) and s["rmse_iv"] < 0.003
        assert s["F"] == pytest.approx(truth[e]["F"], abs=0.02) and s["forward"]["r2"] > 0.99999
    assert r["slices"][-1]["forward"]["q_htb"] == pytest.approx(Q, abs=1e-3)
    for p in r["params"]:
        assert vs.durrleman_min(p) >= 0
    for a, b in zip(r["params"], r["params"][1:]):
        assert vs.calendar_min(a, b) >= -1e-7


def test_inverted_iv_is_not_treated_as_calendar_arbitrage():
    """近端 IV 高（财报 / FOMC 倒挂）但总方差仍递增：合法，不修；总方差下降才修，且修后无日历套利。"""
    ch, _ = make_chain(NOW, EXPS[2:4])
    near = np.array([e == EXPS[2] for e in ch.expiry])

    def scaled(mult):
        c, _ = make_chain(NOW, EXPS[2:4])
        for e in EXPS[2:4]:
            m = np.array([x == e for x in c.expiry])
            tau = vs.tau_eff(e, NOW, 390)
            f = 700 * math.exp((R - Q) * tau)
            px = sf.b76_price(f, c.strike[m], tau, c.iv[m] * (mult if e == EXPS[2] else 1), c.is_call[m].astype(bool), R)
            c.bid[m], c.ask[m] = np.maximum(px - 0.005, 0), px + 0.005
        return vs.calibrate(c, 700.0, NOW, EU)
    assert near.any()
    ok = scaled(1.5)
    r = ok["arb"]["by_expiry"][1]
    assert r["iv_inverted"] and not r["theta_repaired"] and ok["arb"]["ok"]
    assert ok["slices"][0]["skew"]["atm_iv"] == pytest.approx(1.5 * SIG0, abs=0.01)  # 倒挂保留，没有被抹平
    bad = scaled(3.0)
    assert bad["arb"]["by_expiry"][1]["theta_repaired"] and bad["arb"]["by_expiry"][1]["calendar_min"] >= -1e-7


def test_term_structure_and_cone_tenors(cal):
    _, _, r = cal
    t = vs.term_structure(r["params"], r["slices"], NOW, 390)
    assert t["tenors"]["7d"]["atm_iv"] == pytest.approx(SIG0, abs=0.002)
    assert t["tenors"]["30d"]["atm_iv"] == pytest.approx(SIG0, abs=0.002) and t["contango_60_30"] == pytest.approx(0, abs=0.002)
    assert all(f["sigma_fwd"] == pytest.approx(SIG0, abs=0.01) for f in t["forward_iv"])
    c = vs.cone_iv(r["params"])
    assert c["20d"] == pytest.approx(SIG0, abs=0.002) and set(c) == {"5d", "10d", "20d", "30d", "60d", "90d"}
    short = vs.calibrate(make_chain(NOW, EXPS[:3])[0], 700.0, NOW, EU)
    assert vs.cone_iv(short["params"])["90d"] is None                        # 超出期限范围不外推


# ---------------- 3.2 因子 ----------------
def test_fixed_delta_grid_rr_bf_tilt(cal):
    _, _, r = cal
    m, p = r["slices"][4]["skew"], r["params"][4]
    assert len(m["grid"]) == 9 and m["grid"][4]["ratio"] == pytest.approx(1.0)
    assert m["rr25"] == pytest.approx(m["iv_25c"] - m["iv_25p"]) and m["rr25"] < 0
    assert m["bf25"] == pytest.approx((m["iv_25c"] + m["iv_25p"]) / 2 - m["atm_iv"])
    iv = lambda k: math.sqrt(float(sf.essvi_w(np.array([k]), p["theta"], p["rho"], p["psi"])[0]) / p["tau"])  # noqa: E731
    assert m["tilt_call"] == pytest.approx(iv(m["k15c"]) / m["atm_iv"] - 1, abs=1e-6)
    assert m["tilt_put"] == pytest.approx(-(iv(m["k15p"]) / m["atm_iv"] - 1), abs=1e-6) and m["tilt_put"] < 0
    assert m["flex"] is not None and r["slices"][4]["liquidity"]["status"] == "ok"


def test_shear_detects_kinks(cal):
    _, _, r = cal
    s, p = r["raw"][4], r["params"][4]
    base = vs.shear(s, p)
    iv = s["iv"].copy()
    i = int(np.argmin(np.abs(s["k"] - 0.02)))
    iv[i] += 0.01
    assert vs.shear({**s, "iv": iv, "w_mkt": iv ** 2 * s["tau"]}, p) > 5 * max(base, 1e-9)


def test_txn_richness(cal):
    _, _, r = cal
    s, p = r["raw"][4], r["params"][4]
    F, tau, r_ = s["F"], s["tau"], s["r"]
    q = lambda K: math.sqrt(float(sf.essvi_w(np.array([math.log(K / F)]), p["theta"], p["rho"], p["psi"])[0]) / tau)  # noqa: E731

    def trades(slope_c, slope_p):
        out = []
        for K in (660, 675, 690, 715, 730, 745):
            k = math.log(K / F)
            sig = q(K) + slope_c * max(k, 0) + slope_p * max(-k, 0)
            out.append({"strike": float(K), "is_call": K > F, "price": float(sf.b76_price(F, np.array([K]), tau, sig, K > F, r_)[0]), "size": 10, "spot": 700.0})
        return out
    flat = vs.txn_fit(trades(0, 0), s, p)
    assert flat["status"] == "ok" and flat["richness_call"] == pytest.approx(0, abs=1e-6) and flat["richness_put"] == pytest.approx(0, abs=1e-6)
    up = vs.txn_fit(trades(0.5, 0.5), s, p)
    assert up["richness_call"] > 0.05 and up["richness_put"] > 0.05           # 成交比报价更陡 → 主动买入推高翼部
    assert vs.txn_fit(trades(0, 0)[:4], s, p)["status"] == "insufficient_sample"
    one = vs.txn_fit([t for t in trades(0, 0) if not t["is_call"]] * 2, s, p)
    assert one["richness_call"] is None and one["richness_put"] is not None


def test_smoother_and_seasonality():
    sm = vs.Smoother(30)
    for i in range(40):
        v = sm.push(i, {"a": float(i), "b": None if i % 2 else 1.0})
    assert v["a"] == pytest.approx(np.mean(range(10, 40))) and v["b"] == 1.0
    assert [vs.half_hour(m) for m in (569, 570, 600, 601, 960, 961)] == [None, 0, 0, 1, 12, None]
    days = [{0: {"tilt_call": x}} for x in (1.0, 2.0, 3.0)]
    s = vs.seasonality(days, "tilt_call", 2)
    assert s["buckets"][0] == {"bucket": 0, "n": 2, "mean": 2.5, "sd": pytest.approx(math.sqrt(0.5))} and len(s["buckets"]) == 13
    assert s["buckets"][1]["mean"] is None and vs.seasonality(days, "tilt_call", 15)["status"] == "insufficient_sample"


# ---------------- 事件方差 ----------------
def test_event_effective_day():
    assert vs.Event(date(2026, 12, 16), "BMO").effective == date(2026, 12, 16)
    assert vs.Event(date(2026, 12, 16), "AMC").effective == date(2026, 12, 17)
    assert vs.Event(date(2026, 12, 24), "AMC").effective == date(2026, 12, 28)   # 圣诞 + 周末
    with pytest.raises(ValueError):
        vs.parse_events("SPY:2026-12-16:XX")


def _kink_node(dte, iv):
    return {"expiry": (NOW.date() + timedelta(days=dte)).isoformat(),
            "tau": dte / 365, "skew": {"atm_iv": iv}}


def test_event_kink_matches_effective_date_and_reports_forward_iv():
    near, far = _kink_node(7, .20), _kink_node(14, .29)
    lower = vs.Event(date.fromisoformat(near["expiry"]), "BMO", "lower boundary")
    upper = vs.Event(date.fromisoformat(far["expiry"]) - timedelta(days=1), "AMC", "earnings")
    kink, = vs.detect_event_variance_kink([far, near], NOW, [lower, upper])
    assert kink["from"] == near["expiry"] and kink["to"] == far["expiry"]
    assert kink["iv_jump"] == pytest.approx(.09)
    assert kink["iv_fwd"] == pytest.approx(math.sqrt(2 * .29**2 - .20**2))
    assert kink["fwd_ratio"] == pytest.approx(kink["iv_fwd"] / .245)
    assert kink["matched_event"] == {"day": upper.day.isoformat(), "timing": "AMC",
                                     "name": "earnings", "effective": far["expiry"]}
    assert kink["kind"] == "scheduled_kink"
    unmatched, = vs.detect_event_variance_kink([near, far], NOW, [lower])
    assert unmatched["kind"] == "unscheduled_kink" and unmatched["matched_event"] is None


def test_event_kink_filters_dirty_nodes_and_uses_full_curve_median():
    near, far = _kink_node(7, .20), _kink_node(14, .29)
    dirty = [_kink_node(8, .049), _kink_node(9, 1.81), _kink_node(10, float("nan")),
             {**_kink_node(-1, .15), "tau": .001}, {**_kink_node(11, .5), "status": "unavailable"}]
    longer = _kink_node(46, .65)
    kink, = vs.detect_event_variance_kink([near, *dirty, far, longer], NOW)
    assert kink["from"] == near["expiry"] and kink["to"] == far["expiry"]
    assert kink["fwd_ratio"] == pytest.approx(kink["iv_fwd"] / .29)
    assert vs.detect_event_variance_kink([_kink_node(7, .20), _kink_node(14, .21), _kink_node(21, .22)], NOW) == []


def test_event_kink_ratio_rule_and_inclusive_dte():
    near, far = _kink_node(38, .20), _kink_node(45, .235)
    kink, = vs.detect_event_variance_kink([near, far], NOW)
    assert kink["dte"] == 45 and kink["fwd_ratio"] >= 1.35
    assert kink["iv_jump"] == pytest.approx(.035)
    assert vs.detect_event_variance_kink([near, _kink_node(46, .30)], NOW) == []
    assert vs.detect_event_variance_kink([near, {**far, "tau": near["tau"]}], NOW) == []


def test_event_variance_both_directions():
    base, ev = 0.20, 0.90
    term = math.sqrt((base ** 2 * 4 + ev ** 2) / 5)
    assert vs.sigma_event(term, base, 5) == pytest.approx(ev) and vs.sigma_base(term, ev, 5) == pytest.approx(base)
    assert vs.event_move(ev) == pytest.approx(math.sqrt(2 / math.pi) * ev / math.sqrt(252))
    assert vs.event_sigma_from_move(vs.event_move(ev)) == pytest.approx(ev)
    assert vs.sigma_event(0.1, 0.2, 5) is None and vs.sigma_base(0.1, 0.9, 5) is None   # 负方差：不造数
    event = vs.Event(date(2026, 12, 15), "BMO")
    slices = [
        {"expiry": "2026-12-14", "tau": 1 / 252, "skew": {"atm_iv": .30}},
        {"expiry": "2026-12-15", "tau": 3 / 252, "skew": {"atm_iv": .20}},
        {"expiry": "2026-12-16", "tau": 3 / 252, "skew": {"atm_iv": .20}},
    ]
    assert vs.event_block(slices, event, NOW)["status"] == "unavailable"
    e = vs.Event(date(2026, 12, 14), "AMC", "财报")
    sl = []
    for x, d in (("2026-12-11", 1.5), ("2026-12-18", 6.0), ("2027-01-15", 24.0)):
        v = base if d < 2 else math.sqrt((base ** 2 * (d - 1) + ev ** 2) / d)
        sl.append({"expiry": x, "tau": d / 252, "skew": {"atm_iv": v}})
    b = vs.event_block(sl, e, NOW)
    assert b["event"]["effective"] == "2026-12-15" and b["sigma_base"] == pytest.approx(base) and b["sigma_event"] == pytest.approx(ev)
    assert [r["base_iv"] for r in b["by_expiry"]] == pytest.approx([base, base])
    h = vs.event_block(sl, e, NOW, vs.event_move(ev))
    assert h["sigma_base"] == pytest.approx(base) and h["base_from"] == ["历史事件跳空反推"]
    assert vs.event_block(sl, vs.Event(date(2026, 12, 9)), NOW)["status"] == "unavailable" and vs.event_block(sl, None, NOW)["status"] == "unavailable"


# ---------------- RV ----------------
def daily(n=360, sig=0.16, seed=1, end=date(2026, 12, 9)):
    from app.engine.clock import is_trading_day
    rng, rows, c, days, d = np.random.default_rng(seed), [], 700.0, [], end
    while len(days) < n:
        if is_trading_day(d):
            days.append(d)
        d -= timedelta(days=1)
    for d in reversed(days):
        o = c * math.exp(rng.normal(0, sig * math.sqrt(0.2 / 252)))
        p = o * np.exp(np.cumsum(rng.normal(0, sig * math.sqrt(0.8 / 252 / 390), 390)))
        rows.append({"day": d.isoformat(), "open": o, "high": float(max(o, p.max())), "low": float(min(o, p.min())), "close": float(p[-1])})
        c = float(p[-1])
    return rows


def test_yz_gk_cone_and_ex_event():
    rows = daily()
    c = rv.cone(rows)["windows"]
    for n in (5, 10, 20, 30, 60, 90):
        q = c[f"{n}d"]["cone"]
        assert q["min"] <= q["p25"] <= q["median"] <= q["p75"] <= q["max"] and c[f"{n}d"]["samples"] == 252
    assert c["90d"]["yz"] == pytest.approx(0.16, rel=0.2) and c["90d"]["gk"] is not None
    assert rv.cone(rows[-60:])["windows"]["20d"]["status"] == "insufficient_sample" and rv.cone(rows[-60:])["windows"]["90d"]["cone"] is None
    gap = [dict(r) for r in rows]
    for k in ("open", "high", "low", "close"):
        for r in gap[-5:]:
            r[k] *= 1.15                                                     # 倒数第 5 天跳空 15%
    e = vs.Event(date.fromisoformat(gap[-5]["day"]), "BMO")
    assert rv.cone(gap)["windows"]["20d"]["yz"] > 2 * c["20d"]["yz"]
    assert vs.yz_ex(gap, [e], 20) == pytest.approx(c["20d"]["yz"], rel=0.3) and vs.yz_ex(gap[-10:], [e], 20) is None


# ---------------- 服务 ----------------
class OpenD:
    """假 OpenD：只实现本服务用到的三个接口。"""
    def __init__(self, chain):
        self.rows = [{**r, "code": f"O{i}"} for i, r in enumerate(chain_rows(chain))]
        self.snaps, self.chains = [], 0

    def get_option_chain(self, code, start, end):
        self.chains += 1
        r = [x for x in self.rows if x["strike_time"] == start[:10]]
        return 0, pd.DataFrame({"code": [x["code"] for x in r], "strike_price": [x["option_strike_price"] for x in r]})

    def get_option_expiration_date(self, code):
        return 0, pd.DataFrame({"strike_time": sorted({x["strike_time"] for x in self.rows})})

    def get_market_snapshot(self, codes):
        self.snaps.append(len(codes))
        s = set(codes)
        return 0, pd.DataFrame([x for x in self.rows if x["code"] in s])

    def request_history_kline(self, code, **kw):
        return 0, pd.DataFrame([{"time_key": r["day"] + " 00:00:00", **r} for r in daily()]), None


def test_cone_vrp_adds_causal_five_minute_track_on_half_day():
    from app.services.vol_surface_service import VolSurfaceService

    now = datetime(2026, 11, 27, 9, 49, tzinfo=ET)
    day = now.date().isoformat()
    start = wall(now.replace(hour=9, minute=30))
    closes = [100, 101, 106]
    all_prices = [*closes, 1000]
    bars = [{"time": start + (i + 1) * 300, **dict.fromkeys(("open", "high", "low", "close"), c)}
            for i, c in enumerate(all_prices)]
    daily = {"asof": "2026-11-25", "source": "test", "rows": [],
             "cone": {"windows": {"20d": {"yz": .15, "status": "ok"}}}}
    view = {"status": "ok", "at": now.isoformat(), "day": day, "cone_iv": {}, "replay": {},
            "slices": [{"skew": {"atm_iv": .24}}], "atm_0dte": {"mode": "locked", "value": .20},
            "term": {"tenors": {"30d": {"atm_iv": .30}}}}
    svc = object.__new__(VolSurfaceService)
    svc._daily = {"SPX": daily}
    svc._cur = {"SPX": {"view": view, "at": now}}
    svc._sess = {"SPX": 405}
    svc._events = lambda _: []
    svc.now_fn = lambda: now
    svc.klines = types.SimpleNamespace(bars=lambda *_: bars)
    svc.history = types.SimpleNamespace(get=lambda *_: (daily, None))
    svc._at = lambda *_: (view, {"bars": bars})

    expected = rv.realized_5m(closes, 42)
    for asof in (None, now):
        vrp = svc.cone_view("SPX", at=asof)["vrp"]
        assert {key: vrp[key] for key in expected} == pytest.approx(expected)
        assert vrp["vrp_intraday_5m"] == pytest.approx(.24 - expected["rv_5m"])
        assert vrp["iv_rv_ratio"] == pytest.approx(2)
        assert vrp["intraday"] == pytest.approx(.20 - vrp["gk_intraday"])
        assert vrp["overnight"] == pytest.approx(.30 - .15)

    daily["cone"]["windows"]["20d"]["yz"] = 0
    too_early = svc.cone_view("SPX", at=now - timedelta(minutes=5))["vrp"]
    assert all(too_early[key] is None for key in (*expected, "vrp_intraday_5m", "iv_rv_ratio"))


def test_pick_strikes_keeps_near_money():
    from app.services.vol_surface_service import pick_strikes
    ks = [float(k) for k in range(500, 901)]
    got = pick_strikes(ks, 700.0, 0.2, 60)
    assert len(got) == 60 and set(range(690, 711)) <= {int(k) for k in got} and min(got) < 580 and max(got) > 840


async def test_service_quotes_push_micro_cone_and_replay(settings):
    settings = settings.model_copy(update={"VOL_EVENTS": "*:2026-12-16:DMH:FOMC", "VOL_FULL_EVERY": 2, "MOOMOO_OPTION_CODE_MAP": "SPX:-"})
    app = create_app(settings, start_sources=False, analytics_loop=False, scanner_loop=False, replay_flow=False)
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="on"))
    task = asyncio.create_task(srv.serve())
    while not srv.started:
        await asyncio.sleep(0.02)
    port = srv.servers[0].sockets[0].getsockname()[1]
    assert port not in (8765, 8766)
    svc = app.state.vol
    clock = [NOW]
    svc.now_fn = lambda: clock[0]
    ch, _ = make_chain(NOW, EXPS, sizes=True)
    od = OpenD(ch)
    try:
        async with await asyncio.to_thread(httpx.AsyncClient, base_url=f"http://127.0.0.1:{port}", timeout=60) as c:
            async def get(path, code=200, **kw):
                r = await c.get(path, params=kw)
                assert r.status_code == code, r.text
                return r.json()
            await get("/api/vol/surface", 404, ticker="NOPE")
            await get("/api/vol/micro", 400, ticker="SPY", season=20)
            await get("/api/vol/cone", 400, ticker="SPY", event="bad")
            assert (await get("/api/vol/surface", ticker="SPY"))["status"] == "warming"
            assert (await get("/api/vol/surface", ticker="SPX"))["status"] == "no_source"  # 测试配置里 SPX 没有期权链
            assert svc.watched() == ["SPY"]
            svc._seen.clear()
            # OpenD 报价：首轮全量，之后只拉近端一批；合约表每日一次
            sdk = types.SimpleNamespace(RET_OK=0, KLType=types.SimpleNamespace(K_DAY="K_DAY"))
            svc.moomoo = types.SimpleNamespace(ctx=od, sdk=sdk, state=types.SimpleNamespace(status="connected"))
            svc.chain = types.SimpleNamespace(index_spot=lambda t: 700.0, resolve_option_code=lambda t: ("US.SPY", od.get_option_expiration_date("")[1]), _source=lambda: "moomoo")
            async with connect(f"ws://127.0.0.1:{port}/ws") as ws:
                await ws.send(json.dumps({"op": "subscribe", "topics": ["volsurf:SPY", "volmicro:SPY"]}))
                assert json.loads(await ws.recv())["type"] == "subscribed"
                assert svc.watched() == ["SPY"]
                await asyncio.to_thread(svc.fetch_quotes, "SPY", True)
                n, calls = len(od.snaps), od.chains
                await asyncio.to_thread(svc.fetch_quotes, "SPY", False)
                assert len(od.snaps) == n + 1 and od.chains == calls and max(od.snaps) <= 400
                await svc.on_chain("SPY", ch, 1.0, {}, NOW)                   # 有报价簿时忽略 300 s 快照
                svc.on_rows([{"aggregate_id": f"t{i}", "kind": "order", "occurred_at": (NOW - timedelta(seconds=5)).isoformat(), "ticker": "SPY",
                              "expiration": "2026-12-10", "right": rt, "strike": k, "contracts": 10, "avg_fill_usd": px, "underlying_price_usd": 700.0,
                              "contains_stock_leg": False} for i, (rt, k, px) in enumerate(
                                  [(("C" if ch.is_call[j] else "P"), float(ch.strike[j]), float(ch.ask[j] + ch.bid[j]) / 2) for j in range(len(ch))
                                   if ch.expiry[j] == EXPS[0] and abs(ch.strike[j] - 700) <= 15 and (ch.strike[j] > 700) == bool(ch.is_call[j])])])
                await asyncio.to_thread(svc.tick)
                got = {}
                while len(got) < 2:
                    for it in json.loads(await asyncio.wait_for(ws.recv(), 10))["items"]:
                        got[it["type"]] = it
            s = got["volsurf"]["surface"]
            assert s["status"] == "ok" and s["arb"]["ok"] and len(s["slices"]) == len(EXPS) and s["clock"]["m_year"] == 98_280 and s["spot"] == 700.0
            assert s["american"] and s["slices"][0]["is_0dte"] and s["atm_0dte"]["mode"] == "live" and s["slices"][3]["svi_raw"]["success"]
            p = got["volmicro"]["point"]
            assert set(p) == {"time", "front", "30d"} and p["front"]["tilt_put"] < 0 and p["front"]["liq_otm_call"] > 0 and p["30d"]["flex"] is not None
            assert p["front"]["richness_put"] == pytest.approx(0, abs=0.03) and p["30d"]["richness_put"] is None
            v = await get("/api/vol/surface", ticker="SPY")
            assert v["live"] and v["slices"] == s["slices"]
            assert v["event_kinks"] == s["event_kinks"] == []
            for label in ("7d", "30d"):
                tenor = v[f"const_{label}"]
                assert tenor == v["term"]["tenors"][label]
                assert tenor["nrr"] == pytest.approx(-tenor["rr25"] / tenor["atm_iv"])
                assert tenor["nbf"] == pytest.approx(tenor["bf25"] / tenor["atm_iv"])
            skew = v["slices"][0]["skew"]
            assert skew["rr25"] == pytest.approx(skew["iv_25c"] - skew["iv_25p"])
            assert skew["nrr"] == pytest.approx(-skew["rr25"] / skew["atm_iv"])
            saved = {k: val for k, val in v.items() if k not in {"const_7d", "const_30d"}}
            restored = svc._with_constant_tenors("SPY", saved)
            assert restored["const_7d"] == v["const_7d"]
            assert restored["const_30d"] == v["const_30d"]
            # 一帧坏数据不清掉好曲面
            empty = make_chain(NOW, EXPS[:1])[0]
            empty.bid[:] = 0
            svc.submit("SPY", empty, 700.0, NOW, "x")
            await asyncio.to_thread(svc.tick)
            assert (await get("/api/vol/surface", ticker="SPY"))["status"] == "ok"
            # 波动率锥 / VRP / 事件
            assert (await get("/api/vol/cone", ticker="SPY"))["status"] == "warming"
            await asyncio.to_thread(svc.load_daily, "SPY")
            k = await get("/api/vol/cone", ticker="SPY")
            assert k["daily_source"] == "opend" and k["windows"]["20d"]["samples"] == 252 and k["atm"]["20d"] == pytest.approx(SIG0, abs=0.01)
            assert k["vrp"]["overnight"] == pytest.approx(k["vrp"]["atm_30d"] - k["vrp"]["yz_20d"])
            assert k["vrp"]["gk_intraday"] > 0 and k["vrp"]["intraday"] == pytest.approx(k["vrp"]["atm_0dte"]["value"] - k["vrp"]["gk_intraday"])
            assert k["event"]["event"]["name"] == "FOMC" and k["ex_event_rv"] is None
            m = await get("/api/vol/cone", ticker="SPY", event="2026-12-15:AMC", move=1.0)
            assert m["event"]["event"]["effective"] == "2026-12-16" and m["event"]["move_pct"] == pytest.approx(1.0)
            # 尾盘：0DTE 基准锁定
            clock[0] = datetime(2026, 12, 10, 15, 20, tzinfo=ET)
            svc.submit("SPY", ch, 700.0, clock[0], "x")
            await asyncio.to_thread(svc.tick)
            t = await get("/api/vol/surface", ticker="SPY")
            assert t["clock"]["late"] and t["atm_0dte"]["mode"] == "locked" and t["atm_0dte"]["value"] == pytest.approx(s["atm_0dte"]["value"])
            mic = await get("/api/vol/micro", ticker="SPY", season=30)
            assert mic["status"] == "ok" and mic["day"] == "2026-12-10" and len(mic["points"]) == 2
            assert mic["season"]["front"]["tilt_call"]["status"] == "insufficient_sample" and mic["season_window"] == 30
            h = await get("/api/health")
            assert h["vol_surface"]["ready"]["SPY"] and h["vol_surface"]["errors"] == 0 and h["nightwatch_units"]["used"] == 0
            assert {"uoa", "flow_panel", "time_sales", "pressure_map", "warmup"} <= set(h)
            # 收盘后不再产出微观点；重启从持久化的最近一帧恢复
            clock[0] = datetime(2026, 12, 10, 16, 30, tzinfo=ET)
            await asyncio.to_thread(svc.tick)
            assert len((await get("/api/vol/micro", ticker="SPY"))["points"]) == 2
            svc._cur.clear()
            await asyncio.to_thread(svc.load_base, "SPY")
            again = await get("/api/vol/surface", ticker="SPY")
            assert again["status"] == "ok" and again["live"] is False
    finally:
        srv.should_exit = True
        await task


def test_backfill_from_lake_builds_seasonality(settings, tmp_path):
    from app.services.vol_surface_service import VolSurfaceService
    chains = {d: make_chain(datetime(2026, 12, d, 10, 0, tzinfo=ET), [date(2026, 12, d)], sizes=True)[0] for d in (8, 9)}
    rp = types.SimpleNamespace(_candidates=lambda: ["2026-12-08", "2026-12-09", "2026-12-10"], _snap_files=lambda t, day: [(day, 0), (day, 20)],
                               _load_chain=lambda f: (chains[int(f[0][-2:])], 700.0, datetime.fromisoformat(f"{f[0]}T10:{f[1]:02d}:00").replace(tzinfo=ET)))
    svc = VolSurfaceService(settings, None, None, rp, None, None, now_fn=lambda: NOW)
    svc.backfill("SPY")
    assert svc.stats["backfilled_days"] == 2 and (svc.dir / "micro/2026-12-08/SPY.json").is_file()
    v = svc.micro_view("SPY", 15)
    b = v["season"]["front"]["tilt_put"]["buckets"]
    assert v["day"] == "2026-12-09" and v["season_days"] == 1 and b[1]["n"] == 1 and b[1]["sd"] is None and b[0]["n"] == 0
    svc.backfill("SPY")
    assert svc.stats["backfilled_days"] == 2                                  # 已补过的日子直接读缓存


def test_occ_cash_threshold_per_contract_not_spot():
    for spot in (20., 700.):
        for special in (True, False):
            divs = [vs.Dividend(EXPS[1], x, special) for x in (.124, .125)]
            e = vs.escrowed_spot(spot, divs, EXPS[2], NOW, [(0., 0.)])
            assert e['n_occ_adjusted'] == 1 and e['pv_div'] == pytest.approx(.124)
        assert vs.escrowed_spot(spot, [vs.Dividend(EXPS[1], .2, True)], EXPS[2], NOW, [(0., 0.)], special_usd=25)['n_div'] == 1
