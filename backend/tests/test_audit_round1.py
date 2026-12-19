"""第一轮审计（docs/audit_round1_4txt.md）Batch 1 回归：4 个 P0 探针反例 + 高危 P1。"""
import math
from datetime import date, datetime, timedelta

import numpy as np
import pytest

from app.engine import hgreeks as H
from app.engine.clock import YEAR_MIN
from app.engine.greeks import bsm_price
from app.timeutil import ET

S0, TAU0, IV0 = 6000.0, 0.002, 0.18


def _row(right, K, oi, iv=IV0, mid=None, bid=None, ask=None):
    return {"right": right, "strike": float(K), "iv": iv, "bid": bid, "ask": ask, "mid": mid, "oi": oi, "volume": 0.0}


def _two_leg():
    """P0-02 / P1-10 探针：6000C OI=2000、5880P OI=1000。"""
    return [_row("C", 6000, 2000.0), _row("P", 5880, 1000.0)]


# ---------------- P0-01：Charm 5 分钟时钟量纲 ----------------
def test_p0_01_charm_uses_same_clock_as_tau():
    rows = [_row("C", 6010, 1000.0, iv=0.23)]
    tau = 60.0 / YEAR_MIN                                        # 业务时钟下剩 60 个交易分钟
    biz = H.three_factor_demand(rows, S0, tau, delta_spot_pct_5m=0, delta_iv_pts_5m=0, clock_minutes_per_year=YEAR_MIN)
    nat = H.three_factor_demand(rows, S0, tau, delta_spot_pct_5m=0, delta_iv_pts_5m=0)
    cb, cn = biz["conventions"]["street_oi"]["charm_demand_usd"], nat["conventions"]["street_oi"]["charm_demand_usd"]
    # 旧实现对业务时钟 τ 也按 /365×5/1440 换算 → 低估 525600/102060 = 5.1499118 倍
    assert cb / cn == pytest.approx(525600.0 / YEAR_MIN, rel=1e-12)
    g = H.bsm_greeks(S0, 6010.0, 0.23, tau, True)
    want = -(1000.0 * H.M * float(g["charm_per_year"]) * S0 * 5.0 / YEAR_MIN)
    assert cb == pytest.approx(want, rel=1e-12)
    assert biz["clock_basis"] == "business" and nat["clock_basis"] == "natural"


# ---------------- P0-02：Vanna 阻尼只削正向缓冲 ----------------
def test_p0_02_negative_vanna_sell_pressure_not_damped():
    out = H.build_future_scenarios(_two_leg(), S0, TAU0)
    dn2 = next(s for s in out["scenarios"] if s["move_pct"] == pytest.approx(-2.0))
    assert dn2["negative_gamma_at_target"] is True
    assert dn2["vanna_hedge_usd"] == pytest.approx(-2434455.95, rel=1e-6)   # 旧实现被缩成 -608,613.99
    assert dn2["vanna_damped"] is False


def test_p0_02_positive_vanna_buffer_still_damped_in_negative_gamma():
    rows = [_row("P", 5990, 3000.0), _row("C", 6150, 100.0)]
    out = H.build_future_scenarios(rows, S0, TAU0)
    for s in out["scenarios"]:
        if s["vanna_damped"]:
            assert s["move_pct"] < 0 and s["negative_gamma_at_target"]
            raw = s["vanna_hedge_usd"] / H.VANNA_BUFFER_DAMP
            assert raw > 0 and s["vanna_hedge_usd"] <= raw * 0.25 + 1e-9


# ---------------- P0-03：零 OI 不得产生伪 Flip ----------------
def test_p0_03_zero_oi_has_no_flip():
    rows = [_row("C", 6000, 0.0)]
    z = H.zomma_flip_shift(rows, S0, TAU0)
    assert z["status"] == "unavailable" and z["zero_gamma_f0"] is None and z["zero_gamma_f1"] is None
    sc = H.build_future_scenarios(rows, S0, TAU0)
    assert sc["zero_gamma"] is None and all(s["projected_zero_gamma"] is None for s in sc["scenarios"])


def test_p0_03_first_flip_skips_zero_plateau_but_keeps_real_crossing():
    grid = np.arange(10.0)
    assert H._first_flip(grid, np.zeros(10), 5.0) is None
    assert H._first_flip(grid, np.array([1e-300, -1e-300] * 5), 5.0) is None
    curve = np.array([-4, -3, -2, 0, 0, 0, 2, 3, 4, 5], float)         # 零平台两侧真实异号 → 只认一个穿越
    assert H._first_flip(grid, curve, 0.0) == pytest.approx(2 + 4 * 0.5)


# ---------------- P0-04：重复行权价不得除零 ----------------
def test_p0_04_duplicate_strikes_no_zero_division():
    rows = [_row("C", 6000, 10.0, mid=m, bid=m - 0.05, ask=m + 0.05) for m in (3.0, 4.0, 5.0)]
    out = H.detect_mid_butterfly_violations(rows)                       # 旧实现：ZeroDivisionError
    assert out["n_violations"] == 0
    dd = H.dedupe_rows(rows)
    assert len(dd) == 1 and dd[0]["oi"] == 30.0
    H.local_rnd(rows, S0, TAU0)                                         # 不抛异常


def test_p0_04_identical_duplicate_snapshot_not_double_counted():
    r = _row("C", 6000, 10.0, mid=3.0, bid=2.9, ask=3.1)
    dd = H.dedupe_rows([r, dict(r), _row("P", 5990, 5.0)])
    assert [(x["right"], x["strike"], x["oi"]) for x in dd] == [("C", 6000.0, 10.0), ("P", 5990.0, 5.0)]


# ---------------- P1-07：上墙必须正 GEX ----------------
def test_p1_07_call_wall_requires_positive_gex():
    sep = H.separate_walls([{"strike": 95, "gex": -3}, {"strike": 105, "gex": -1}], 100.0)
    assert sep["call_wall"] is None and sep["put_wall"] == 95
    w = H.resolve_walls(100.0, None, None, [{"strike": 95, "gex": -3}, {"strike": 105, "gex": -1}], None)
    assert w["source"] != "strike_profile" and w["call_wall"] is None


# ---------------- P1-10：projected_zero_gamma 随 IV 冲击重算 ----------------
def test_p1_10_projected_zero_gamma_follows_iv_shock():
    out = H.build_future_scenarios(_two_leg(), S0, TAU0)
    got = [s["projected_zero_gamma"] for s in out["scenarios"]]
    assert got == pytest.approx([5923.7898, 5925.0465, 5927.4575, 5928.5685], abs=1e-3)
    assert all(s["current_zero_gamma"] == pytest.approx(5926.2690, abs=1e-3) for s in out["scenarios"])


# ---------------- P1-13 / P1-01 / P1-17：非有限数与负 OI ----------------
def test_p1_13_hgreeks_rejects_nonfinite_inputs():
    rows = [_row("C", 6000, 100.0)]
    assert H.three_factor_demand(rows, math.inf, TAU0, delta_spot_pct_5m=0, delta_iv_pts_5m=0)["status"] == "unavailable"
    assert H.three_factor_demand(rows, S0, math.nan, delta_spot_pct_5m=0, delta_iv_pts_5m=0)["status"] == "unavailable"
    assert H.three_factor_demand(rows, S0, TAU0, delta_spot_pct_5m=math.nan, delta_iv_pts_5m=0)["status"] == "unavailable"
    for bad in (-5.0, math.nan, math.inf):
        assert H.three_factor_demand([_row("C", 6000, bad)], S0, TAU0, delta_spot_pct_5m=0, delta_iv_pts_5m=0)["status"] == "unavailable"
    with pytest.raises(ValueError):
        H.bsm_greeks(math.inf, 6000.0, 0.2, TAU0, True)


def test_p1_13_preprocess_and_positions_reject_bad_oi():
    from app.engine.exposures import Chain, preprocess
    from app.engine.positions import dealer_positions
    d = date(2026, 12, 18)
    n = 4
    ch = Chain(np.full(n, 6000.0), np.array([True, True, False, True]), [d] * n, np.full(n, 0.2),
               np.array([100.0, math.inf, -5.0, 0.0]), np.array([1.0, 1.0, 1.0, math.nan]), np.ones(n), np.full(n, 1.2))
    c, st = preprocess(ch, 6000.0)
    assert st["dropped_bad_oi"] == 2 and list(c.oi) == [100.0, 0.0]          # 合法 OI=0 保留
    pos = dealer_positions(c, None, today=d)
    assert list(pos["naive:oi"]) == [100.0, 0.0] and pos["volume_missing"] == 1
    with pytest.raises(ValueError):
        dealer_positions(ch, None, today=d)


def test_p1_17_local_rnd_rejects_nan_mid():
    rows = []
    for K in np.arange(S0 - 150, S0 + 151, 10.0):
        for right in ("C", "P"):
            m = float(bsm_price(S0, K, 0.5 / 365, 0.18, right == "C"))
            rows.append(_row(right, K, 100.0, mid=m, bid=m - 0.05, ask=m + 0.05))
    assert H.local_rnd(rows, S0, 0.5 / 365)["status"] == "ok"
    rows = [r for r in rows if (r["right"], r["strike"]) != ("P", 6130.0)]
    for r in rows:
        if (r["right"], r["strike"]) == ("C", 6130.0):
            r["mid"] = math.nan
    out = H.local_rnd(rows, S0, 0.5 / 365)
    if out["status"] == "ok":
        assert all(math.isfinite(out[k]) for k in ("p10", "p25", "p75", "p90"))
        assert np.all(np.isfinite(out["grid"]["pdf"]))
    assert H.local_rnd(rows, S0, 0.5 / 365, r=math.nan)["status"] == "unavailable"


# ---------------- P1-06 / P1-09：服务层同期限墙体 + 5 分钟实际变动 ----------------
def _svc(now_box):
    from tests.synth import make_chain
    from tests.test_micro_service import FakeExpo, FakeKlines, FakeStore
    from app.services.micro_service import MicroService
    now = now_box[0]
    exps = [now.date(), now.date() + timedelta(days=3)]
    chain, _ = make_chain(now, exps, S=700.0)
    chain.oi = np.where(chain.is_call, chain.oi * 3.0, chain.oi)     # 非对称 OI：street_oi 下 C/P Gamma 不再抵消
    frame = {"spot": 700.0, "r": 0.04, "q": 0.012, "inputs": {"clean": chain}, "scopes": {}}
    return MicroService(None, None, FakeStore([]), FakeKlines(), FakeExpo(frame), now_fn=lambda: now_box[0]), frame, exps


def test_p1_09_three_factor_uses_observed_5m_or_flags_missing():
    now = datetime(2026, 12, 15, 11, 0, tzinfo=ET)
    box = [now]
    s, frame, _ = _svc(box)
    first = s.hgreeks_view("SPY")["three_factor"]
    assert first["input_mode"] == "observed_5m" and set(first["missing"]) == {"delta_spot_pct_5m", "delta_iv_pts_5m"}
    assert first["conventions"]["street_oi"]["total_3factor_demand_usd"] is None
    box[0] = now + timedelta(minutes=5)
    frame["spot"] = 707.0
    tf = s.hgreeks_view("SPY")["three_factor"]
    assert tf["input_mode"] == "observed_5m" and tf["complete"] is True
    assert tf["inputs"]["delta_spot_pct_5m"] == pytest.approx(1.0)
    assert tf["conventions"]["street_oi"]["gamma_demand_usd"] is not None
    man = s.hgreeks_view("SPY", delta_spot_pct_5m=0.2)["three_factor"]
    assert man["input_mode"] == "manual" and man["missing"] == []
    assert tf["clock_basis"] == "business"


def test_p1_06_wall_profile_locked_to_expiry():
    now = datetime(2026, 12, 15, 11, 0, tzinfo=ET)
    s, _, exps = _svc([now])
    a, b = s.wall_inputs("SPY", exps[0].isoformat()), s.wall_inputs("SPY", exps[1].isoformat())
    assert a["expiry"] == exps[0].isoformat() and b["expiry"] == exps[1].isoformat()
    assert a["convention"] == b["convention"] == "street_oi" and a["strike_profile"] != b["strike_profile"]
    assert s.wall_inputs("SPY", "2030-01-01")["strike_profile"] == []
    out = s.hgreeks_view("SPY")
    assert out["wall_profile"] == {"expiry": exps[0].isoformat(), "convention": "street_oi",
                                   "n_strikes": out["wall_profile"]["n_strikes"]}
