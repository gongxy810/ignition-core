"""4.txt 验收 4 条 + 手算/边界。"""
import math

import numpy as np
import pytest

from app.engine import hgreeks as H
from app.engine.greeks import bsm_price


def make_rows(spot=6000.0, tau=0.5 / 365, atm=0.18, skew=-0.25, oi=1000.0, bad=None):
    rows = []
    for K in np.arange(spot - 150, spot + 151, 10.0):
        iv = atm + skew * (K / spot - 1.0) + 2.0 * (K / spot - 1.0) ** 2
        for right in ("C", "P"):
            mid = float(bsm_price(spot, K, tau, iv, right == "C"))
            rows.append({"right": right, "strike": float(K), "iv": iv, "bid": mid - 0.05, "ask": mid + 0.05, "mid": mid,
                         "oi": oi, "volume": 10.0})
    if bad:
        for r in rows:
            if (r["right"], r["strike"]) == bad:
                r["mid"] *= 3.0 if False else 1.0
                r["mid"] = r["mid"] + 8.0; r["bid"] = r["mid"] - .05; r["ask"] = r["mid"] + .05
    return rows


def test_vanna_demand_multiplies_spot_no_7000x_error():
    rows = make_rows(spot=6000.0)
    out = H.three_factor_demand(rows, 6000.0, 0.5 / 365, delta_spot_pct_5m=0.0, delta_iv_pts_5m=1.0)
    c = out["conventions"]["street_oi"]
    assert c["vanna_demand_usd"] == pytest.approx(-c["vanna_shares_per_vol_pt"] * 6000.0 * 1.0)
    assert abs(c["vanna_demand_usd"]) == pytest.approx(abs(c["vanna_shares_per_vol_pt"]) * 6000.0)
    assert out["safety"] == "OBSERVATION_ONLY"
    assert set(out["conventions"]) == {"street_oi", "customer_long_0dte"}


def test_charm_dual_convention_signs_and_5min_calendar_scale():
    rows = make_rows()
    out = H.three_factor_demand(rows, 6000.0, 0.5 / 365, delta_spot_pct_5m=0.2, delta_iv_pts_5m=0.0)
    st, cu = out["conventions"]["street_oi"], out["conventions"]["customer_long_0dte"]
    assert st["charm_demand_usd"] == pytest.approx(-(st["charm_shares_per_day"] * 6000.0 * 5 / 1440))
    assert st["charm_demand_usd"] != pytest.approx(cu["charm_demand_usd"])         # 口径并列且不同
    assert st["gamma_demand_usd"] == pytest.approx(-st["net_gex_1pct"] * 0.2)
    assert st["total_3factor_demand_usd"] == pytest.approx(st["gamma_demand_usd"] + st["vanna_demand_usd"] + st["charm_demand_usd"])


def test_mid_butterfly_violation_detected_and_filtered_from_rnd():
    rows = make_rows(bad=("C", 6050.0))
    mb = H.detect_mid_butterfly_violations(rows)
    assert mb["n_violations"] >= 1 and 6050.0 in mb["strikes"]
    clean = H.detect_mid_butterfly_violations(make_rows())
    assert clean["n_violations"] == 0
    rnd = H.local_rnd(rows, 6000.0, 0.5 / 365)
    assert rnd["status"] == "ok" and rnd["mid_butterfly"]["n_violations"] >= 1
    assert rnd["p10"] < rnd["p25"] < rnd["p75"] < rnd["p90"] and abs(rnd["mode"] - 6000) < 80


def test_local_rnd_discounts_forward_and_leaves_out_of_grid_tails_empty():
    spot, tau, rate = 6000.0, 0.002, 0.05
    rows = make_rows(spot=spot, tau=tau, skew=0.0)
    for row in rows:
        row["mid"] = float(bsm_price(spot, row["strike"], tau, row["iv"], row["right"] == "C", r=rate))
        row["bid"], row["ask"] = row["mid"] - 0.05, row["mid"] + 0.05
    out = H.local_rnd(rows, spot, tau, r=rate, put_wall=5800.0, call_wall=6200.0)
    assert out["status"] == "ok"
    assert out["F"] == pytest.approx(spot * math.exp(rate * tau), abs=1e-9, rel=0)
    assert out["p_below_pw"] is None and out["p_above_cw"] is None


def test_wall_collapse_guard_separates_walls_from_strike_profile():
    prof = [{"strike": 5900.0, "gex": -3e8}, {"strike": 5950.0, "gex": 1e8}, {"strike": 6000.0, "gex": 5e7},
            {"strike": 6050.0, "gex": 4e8}, {"strike": 6100.0, "gex": 1e8}]
    spot = 6000.0
    assert H.walls_collapsed(spot, 6007.0, 5993.0)
    assert H.walls_collapsed(spot, float("nan"), 6100.0)
    assert H.walls_collapsed(spot, 6010.0, 6010.0)              # PW = CW 重合
    assert H.walls_collapsed(spot, 6100.0, 5900.0)              # 颠倒
    assert not H.walls_collapsed(spot, 5900.0, 6100.0)
    out = H.local_rnd(make_rows(), spot, 0.5 / 365, put_wall=6010.0, call_wall=6010.0, strike_profile=prof)
    assert out["wall_guard_triggered"] is True
    assert out["walls"] == {"put_wall": 5900.0, "call_wall": 6050.0}
    assert 0 <= out["p_below_pw"] <= 1 and 0 <= out["p_above_cw"] <= 1
    # 无 profile 仍坍缩 → 不伪造
    none = H.local_rnd(make_rows(), spot, 0.5 / 365, put_wall=6010.0, call_wall=6010.0, strike_profile=[])
    assert none["walls"] == {"put_wall": None, "call_wall": None} and none["p_below_pw"] is None


def test_negative_gamma_down_scenario_has_acceleration_note():
    # 客户净多 0DTE → 做市商双边净空 → 全链负 Gamma
    rows = make_rows()
    out = H.build_future_scenarios(rows, 6000.0, 0.5 / 365, convention="customer_long_0dte")
    assert out["safety"] == "OBSERVATION_ONLY" and out["status"] == "ok"
    dn = [s for s in out["scenarios"] if s["move_pct"] < 0]
    assert dn and all(s["negative_gamma_at_target"] for s in dn)
    assert all("负Gamma区下跌" in s["note"] for s in dn)
    assert all(not s["vanna_damped"] for s in dn)
    assert all(s["dealer_hedge_dir"] == "sell" for s in dn)           # 负 Gamma 下跌 → 追着卖


def test_skew_gamma_and_passive_vs_excess_decomposition():
    out = H.smile_diagnostics(make_rows(), 6000.0, 0.5 / 365, observed_drr25_pts=0.5, spot_move_pct=0.5, bf25_hist=[1, 1.1, 0.9, 1.0, 1.05])
    assert out["status"] == "ok" and -12 <= out["skew_gamma_vol_pts"] <= 12
    assert out["excess_rr25_shift"] == pytest.approx(0.5 - out["passive_spot_slide"])
    assert "bf25_z" in out and math.isfinite(out["bf25"])


def test_speed_cliff_and_zomma_flip_shapes():
    rows = make_rows()
    sc = H.speed_cliff_strike(rows, 6000.0, 0.5 / 365)
    assert sc["status"] == "ok" and abs(sc["speed_cliff_strike"] - 6000.0) <= 600
    # 构造有零Gamma翻转的账面：下方 Put（做市商 −OI）多、上方 Call（+OI）多 → 街口径净 Gamma 随现货过零
    z = H.zomma_flip_shift(rows, 6000.0, 4.0 / 365, convention="customer_long_0dte")
    assert z["status"] in ("ok", "unavailable")      # 全负 Gamma 无翻转时诚实返回 unavailable，不造数
    assert H.bsm_greeks(6000.0, 6000.0, 0.18, 0.5 / 365, True)["zomma"] == pytest.approx(
        (H.bsm_greeks(6000.0, 6000.0, 0.18 + 1e-5, 0.5 / 365, True)["gamma"] - H.bsm_greeks(6000.0, 6000.0, 0.18 - 1e-5, 0.5 / 365, True)["gamma"]) / 2e-5, rel=1e-4)


def test_call_split_ignores_net_gamma_oi():
    from app.engine.call_split import baseline_mode, classify_call_rich
    base = dict(call_active_buy_share=0.70, d_spot=1.0, d_atm_iv=0.5)
    for ng in (-5e6, 5e6, None):                                   # 与 net_gamma_oi 符号无关
        assert classify_call_rich(**base, net_gamma_oi=ng)["state"] == "CALL_SQUEEZE_BULL"
        assert classify_call_rich(call_active_buy_share=0.40, d_spot=1.0, d_atm_iv=0.5, net_gamma_oi=ng)["state"] == "CALL_WALL_SUPPRESS_BEAR"
    assert classify_call_rich(call_active_buy_share=0.70, d_spot=-1, d_atm_iv=0.5)["state"] == "CALL_WALL_SUPPRESS_BEAR"
    assert classify_call_rich(call_active_buy_share=0.30, volume_gt_oi_wall_flow=True, spot=99.5, call_wall=100,
                              call_flex_elevated=True)["state"] == "CALL_SQUEEZE_BULL"                  # Vol>OI 破墙流 + 触墙
    assert baseline_mode(4)["baseline_mode"] == "cold_start_1d" and not baseline_mode(4)["quad_cd_enabled"]
    assert baseline_mode(5)["baseline_mode"] == "tod_ready" and baseline_mode(5)["quad_cd_enabled"]


def test_otm_wing_telemetry_rally_and_rotation_skip():
    from app.engine.flow_pulse import otm_wing_telemetry
    spot = 7000.0
    gens = []
    for i in range(70):
        ts = 1000.0 + i * 10
        evs = []
        if i < 30:       # 前 5 分钟：小额中虚值 Call 主动买（连续同一合约，非新进入）
            evs.append({"ts": ts, "right": "C", "side": "ask", "premium": 4_000, "strike": 7050.0, "contracts": 5})
        elif i >= 40:    # 近 5 分钟：放大 ≥ 2x 且 ≥ $35k
            evs.append({"ts": ts, "right": "C", "side": "ask", "premium": 9_000, "strike": 7050.0, "contracts": 10})
        gens.append({"ts": ts, "spot": spot, "events": evs})
    r = otm_wing_telemetry(gens, {"net_gex": -1e8})
    assert r["rally_otm_confirm"] and r["bands"]["C_mid"]["hit"]
    # 轮换：近 5 分钟才首次出现的合约且首笔 ≥$25k → 跳过
    gens2 = [{"ts": g["ts"], "spot": spot, "events": []} for g in gens]
    gens2[-5]["events"] = [{"ts": gens2[-5]["ts"], "right": "C", "side": "ask", "premium": 60_000, "strike": 7055.0, "contracts": 20}]
    assert not otm_wing_telemetry(gens2)["rally_otm_confirm"]


def test_resolve_walls_fallback_order():
    from app.engine.hgreeks import em_rails_1sd, resolve_walls, wall_probabilities
    S = 7000.0
    prof = [{"strike": S - 50, "gex": -5.0}, {"strike": S - 10, "gex": 1.0}, {"strike": S + 40, "gex": 9.0}, {"strike": S + 80, "gex": 2.0}]
    # 1) 给定墙有效 → given
    assert resolve_walls(S, S - 30, S + 30, prof)["source"] == "given"
    # 2) 坍缩（put 墙在现价上方）→ strike_profile 重拆
    w = resolve_walls(S, S + 10, S + 10, prof, em_rails_1sd(S, 0.2, 0.01))
    assert w["source"] == "strike_profile" and w["put_wall"] == S - 50 and w["call_wall"] == S + 40
    # 3) 无 profile → EM ±1SD
    em = em_rails_1sd(S, 0.2, 0.01)
    w = resolve_walls(S, None, None, None, em)
    assert w["source"] == "em_1sd" and w["put_wall"] == pytest.approx(S - S * 0.2 * 0.1)
    # 4) 都无 → None（前端 —）
    w = resolve_walls(S, None, None, [], None)
    assert w["source"] is None and w["put_wall"] is None and w["call_wall"] is None
    assert em_rails_1sd(S, None, 0.01) is None
    p = wall_probabilities([6900, 7000, 7100], [0.0, 0.5, 1.0], {"put_wall": 6950, "call_wall": 7050})
    assert p["p_below_pw"] == pytest.approx(0.25) and p["p_above_cw"] == pytest.approx(0.25)
    assert wall_probabilities([1, 2], [0, 1], {"put_wall": None, "call_wall": 9})["p_above_cw"] is None


def test_rnd_service_wall_prob_uses_shared_resolver():
    from app.services.rnd_service import RndService
    svc = RndService(object())
    try:
        S = 100.0
        sl = {"skew": {"atm_iv": 0.3}, "tau": 0.01}
        res = {"K_grid": [80.0, 100.0, 120.0], "rnd_cdf": [0.0, 0.5, 1.0]}
        out = svc._wall_prob("X", sl, S, res)            # 无 walls_fn → EM 兜底
        assert out["source"] == "em_1sd" and out["p_below_pw"] is not None
        svc.walls_fn = lambda t, e=None: {"strike_profile": [{"strike": 95.0, "gex": -3.0}, {"strike": 105.0, "gex": 4.0}]}
        assert svc._wall_prob("X", sl, S, res)["source"] == "strike_profile"
        assert svc._wall_prob("X", sl, S, res, allow_live_walls=False)["source"] == "em_1sd"
        assert svc._wall_prob("X", {}, S, res)["source"] == "strike_profile"
        svc.walls_fn = None
        assert svc._wall_prob("X", {}, S, res)["source"] is None
    finally:
        svc.close()


def test_three_factor_uses_sigma_tau_in_right_order():
    """回归：曾把 σ/τ 传反。单合约 Gamma 的名义值必须等于 Q·M·Γ(σ,τ)·S²·1%。"""
    import math
    from app.engine import hgreeks as H
    S, K, iv, tau = 100.0, 100.0, 0.30, 5 / 365
    rows = [{"right": "C", "strike": K, "iv": iv, "bid": 1.0, "ask": 1.2, "mid": 1.1, "oi": 1000.0, "volume": 0.0}]
    out = H.three_factor_demand(rows, S, tau, delta_spot_pct_5m=0.0, delta_iv_pts_5m=0.0)
    d1 = (math.log(S / K) + 0.5 * iv * iv * tau) / (iv * math.sqrt(tau))
    gamma = math.exp(-d1 * d1 / 2) / math.sqrt(2 * math.pi) / (S * iv * math.sqrt(tau))
    got = out["conventions"]["street_oi"]["net_gex_1pct"]
    want = H._book(rows, "street_oi")[0] * H.M * gamma * S * S * 0.01
    assert got == pytest.approx(want, rel=1e-6)
