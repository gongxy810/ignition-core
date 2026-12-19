"""模块 1 引擎测试：module1-implementation.md H 节（Greeks 对照、符号、寻根、Max Pain）+ 时钟 D12 + D2/D4/D9/D11。"""
from __future__ import annotations

from datetime import date, datetime

import numpy as np
import pytest

from app.engine import exposures as ex
from app.engine.clock import YEAR_MIN, remaining_minutes, tau_years
from app.engine.greeks import bsm_price, greeks, iv_to_fraction
from app.timeutil import ET

S0, K0, TAU0, R0, Q0, SIG0 = 100.0, 103.0, 0.08, 0.04, 0.015, 0.22  # module1-formulas §8 的核对参数


@pytest.mark.parametrize("call", [True, False])
def test_greeks_vs_finite_difference(call):
    g = greeks(S0, K0, TAU0, SIG0, call, R0, Q0)
    h = 1e-3
    P = lambda S=S0, t=TAU0, s=SIG0: bsm_price(S, K0, t, s, call, R0, Q0)  # noqa: E731
    D = lambda S=S0, t=TAU0, s=SIG0: greeks(S, K0, t, s, call, R0, Q0)["delta"]  # noqa: E731
    G = lambda S=S0: greeks(S, K0, TAU0, SIG0, call, R0, Q0)["gamma"]  # noqa: E731
    assert g["delta"] == pytest.approx((P(S0 + h) - P(S0 - h)) / (2 * h), rel=1e-6)
    assert g["gamma"] == pytest.approx((D(S0 + h) - D(S0 - h)) / (2 * h), rel=1e-6)
    assert g["vanna"] == pytest.approx((D(s=SIG0 + 1e-5) - D(s=SIG0 - 1e-5)) / 2e-5, rel=1e-5)
    # Charm 按 t 求导 = −∂Δ/∂τ
    assert g["charm"] == pytest.approx(-(D(t=TAU0 + 1e-6) - D(t=TAU0 - 1e-6)) / 2e-6, rel=1e-5)
    assert g["speed"] == pytest.approx((G(S0 + h) - G(S0 - h)) / (2 * h), rel=1e-6)


def test_iv_units_d16():
    assert iv_to_fraction(15.697, "moomoo") == pytest.approx(0.15697)
    assert iv_to_fraction(0.1185, "nightwatch") == pytest.approx(0.1185)
    with pytest.raises(ValueError):
        iv_to_fraction(1, "x")


def test_trading_minute_clock_d12():
    at = lambda s: datetime.fromisoformat(s).replace(tzinfo=ET)  # noqa: E731
    assert remaining_minutes(date(2026, 12, 10), at("2026-12-10T15:00")) == pytest.approx(75)
    assert remaining_minutes(date(2026, 12, 11), at("2026-12-10T15:00")) == pytest.approx(75 + 405)
    # 周五 → 下周一：周末不计
    assert remaining_minutes(date(2026, 12, 14), at("2026-12-11T09:00")) == pytest.approx(405 + 405)
    # 12-25（周五）休市 + 周末不计：12-24 收盘后 → 12-29 只剩 12-28、12-29 两个交易日
    assert remaining_minutes(date(2026, 12, 29), at("2026-12-24T16:30")) == pytest.approx(405 + 405)
    assert remaining_minutes(date(2026, 12, 9), at("2026-12-10T10:00")) == 0
    # 到期前最后几分钟 / 之后：τ 锁定为至少 1 个交易分钟
    assert tau_years(date(2026, 12, 10), at("2026-12-10T16:14:30")) == pytest.approx(1 / YEAR_MIN)
    assert tau_years(date(2026, 12, 10), at("2026-12-10T17:00")) == pytest.approx(1 / YEAR_MIN)


def _chain(strikes, calls, oi, iv=0.2, exp=date(2026, 12, 18), bid=1.0):
    n = len(strikes)
    return ex.Chain(np.array(strikes, float), np.array(calls, bool), [exp] * n, np.full(n, iv), np.array(oi, float),
                    np.array(oi, float), np.full(n, bid), np.full(n, bid + 0.1))


NOW = datetime(2026, 12, 10, 11, 0, tzinfo=ET)


def test_signs_naive():
    c = _chain([100, 105], [True, True], [1000, 500])
    tau = ex.taus(c, NOW)
    e = ex.exposures(c, 100.0, ex.q_hat(c, "naive"), tau)
    assert e["total"]["gex_usd_1pct"] > 0 and e["total"]["dex_shares"] < 0  # 做市商 Call 多头：卖股对冲
    assert ex.exposures(c, 100.0, ex.q_hat(c, "naive"), tau, book_view=True)["total"]["dex_shares"] > 0
    p = _chain([95, 100], [False, False], [1000, 500])
    assert ex.exposures(p, 100.0, ex.q_hat(p, "naive"), ex.taus(p, NOW))["total"]["gex_usd_1pct"] < 0
    # 量纲关系：GEX$1% = GEX_sh1% · S；GEX$1pt = GEX_sh1pt · S
    t = e["total"]
    assert t["gex_usd_1pct"] == pytest.approx(t["gex_shares_1pct"] * 100.0)
    assert t["gex_usd_1pt"] == pytest.approx(t["gex_shares_1pt"] * 100.0)


def test_preprocess_counts():
    c = _chain([50, 100, 101, 102], [True] * 4, [1] * 4)
    c.bid[2] = 0
    c.iv[3] = 0
    clean, st = ex.preprocess(c, 100.0)
    assert st == {"input": 4, "dropped_bid0": 1, "dropped_moneyness": 1, "dropped_no_iv": 1, "dropped_bad_oi": 0, "kept": 1}
    assert list(clean.strike) == [100]


def test_root_picks_nearest_positive_slope_d2():
    # f = (x−98)(x−103)：98 处斜率为负，103 处为正；98 更近但应选 103
    r = ex.find_root(lambda x: (x - 98) * (x - 103), 100.0)
    assert r["status"] == "ok" and r["value"] == pytest.approx(103, abs=1e-3)
    assert sorted(round(x, 2) for x in r["roots"]) == [98.0, 103.0]
    assert ex.find_root(lambda x: -(x - 101), 100.0)["status"] == "no_positive_slope_root"
    assert ex.find_root(lambda x: 1.0, 100.0)["status"] == "no_root"


def test_zero_gamma_synthetic_chain():
    # 下方 Put（负 γ）+ 上方 Call（正 γ）：存在唯一正斜率零点
    c = _chain([90, 95, 105, 110], [False, False, True, True], [3000, 3000, 3000, 3000])
    tau, Q = ex.taus(c, NOW), ex.q_hat(c, "naive")
    zg = ex.zero_gamma(c, 100.0, Q, tau, 0.04, 0.0)
    assert zg["status"] == "ok"
    assert abs(ex.g_agg(zg["value"], c, Q, tau, 0.04, 0.0)) < 1e-3 * max(1.0, abs(ex.g_agg(100.0, c, Q, tau, 0.04, 0.0)))
    assert 90 < zg["value"] < 110
    vt = ex.vol_trigger(c, 100.0, Q, tau, 0.04, 0.0, kappa=0.0)  # κ=0 时与 Zero Gamma 一致
    assert vt["value"] == pytest.approx(zg["value"], abs=0.01)


def test_vflip_vtdiscrete_walls_d4_d11():
    k = np.array([90., 95, 100, 105, 110])
    g = np.array([-2e6, -5e6, 1e6, 3e6, 2e6])
    assert ex.vflip(k, g) == 95.0
    assert ex.vt_discrete(k, g, 100.0) == 95.0
    assert ex.vt_discrete(k, np.array([-5e5, -9e5, 1, 1, 1.]), 100.0) is None  # 未过 −$1M 门槛
    w = ex.walls(k, np.array([0, 0, 1, 5, 2.]), np.array([-3, -7, -1, 0, 0.]))
    assert w == {"call_wall": 105.0, "put_wall": 95.0, "abs_gamma": 95.0}
    w2 = ex.walls(k, np.full(5, -1.0), np.full(5, 1.0))
    assert w2["call_wall"] is None and w2["put_wall"] is None


def test_max_pain_hand_example():
    # 行权价 95/100/105；Call OI 100@100、Put OI 100@100、Call 50@105、Put 50@95
    c = _chain([100, 100, 105, 95], [True, False, True, False], [100, 100, 50, 50])
    # P=95: Call: 0 ;Put@100: 5*100 =500; Put@95:0 → 500·M ; P=100: Put@95 0, Call@100 0 → 0 ; P=105: Call@100 5·100=500
    assert ex.max_pain(c, date(2026, 12, 18)) == 100.0
    assert ex.max_pain(c, date(2027, 1, 1)) is None  # 不混到期日


def test_em_and_gex_levels_d9():
    c = _chain([99, 100, 100, 101], [True, True, False, False], [1, 1, 1, 1])
    c.bid[:] = [2.0, 1.5, 1.4, 2.0]
    c.ask[:] = [2.2, 1.7, 1.6, 2.2]
    em = ex.em_1d(c, 100.2, date(2026, 12, 10))
    assert em["status"] == "ok" and em["strike"] == 100 and em["value"] == pytest.approx(1.6 + 1.5)
    lv = ex.gex_levels(np.array([97., 99, 100, 101, 104]), np.array([9, 1, -4, 2, 9.]), np.array([0, 2, 0, -1, 0.]),
                       100.0, 2.0)
    assert [x["strike"] for x in lv["levels"]] == [99.0, 100.0, 101.0]
    assert [x["rank"] for x in lv["levels"]] == [1, 2, 3]
    assert ex.gex_levels(np.array([100.]), np.array([1.]), np.array([1.]), 100, None)["status"] == "unavailable"


def test_compute_levels_end_to_end():
    strikes = np.arange(80, 121, 1.0)
    calls = np.r_[np.ones(len(strikes), bool), np.zeros(len(strikes), bool)]
    ks = np.r_[strikes, strikes]
    oi = np.where(calls, np.maximum(0, ks - 95) * 100 + 10, np.maximum(0, 105 - ks) * 100 + 10)
    c = ex.Chain(ks, calls, [date(2026, 12, 10)] * len(ks) + [], np.full(len(ks), 0.18), oi, oi / 2,
                 np.full(len(ks), 0.5), np.full(len(ks), 0.6))
    lv = ex.compute_levels(c, 100.0, NOW, r=0.04, q=0.012)
    assert lv["status"] == "ok"
    for key in ("zero_gamma", "vol_trigger", "em_1d", "gex_levels", "max_pain"):
        assert key in lv
    assert lv["call_wall"] is not None and lv["put_wall"] is not None
    assert lv["zero_dte_walls"]["status"] == "ok"
    assert lv["params"] == {"r": 0.04, "q": 0.012, "M": 100.0}
