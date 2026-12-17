"""规格书 07 三阶 Greeks（Zomma / Color / Vomma）闭式 vs 有限差分；Call/Put 同值边界。"""
import numpy as np
import pytest

from app.engine.greeks import bsm_price, greeks

S, K, TAU, IV, R, Q = 5000.0, 5020.0, 0.02, 0.18, 0.04, 0.012


def _g(s=S, tau=TAU, iv=IV, call=True):
    return greeks(s, K, tau, iv, call, R, Q)


@pytest.mark.parametrize("call", [True, False])
def test_zomma_matches_fd(call):
    h = 1e-5
    fd = (_g(iv=IV + h, call=call)["gamma"] - _g(iv=IV - h, call=call)["gamma"]) / (2 * h)
    assert float(_g(call=call)["zomma"]) == pytest.approx(float(fd), rel=1e-5)


@pytest.mark.parametrize("call", [True, False])
def test_color_matches_fd(call):
    h = 1e-7
    fd = (_g(tau=TAU + h, call=call)["gamma"] - _g(tau=TAU - h, call=call)["gamma"]) / (2 * h)   # 规格式 = ∂Γ/∂τ
    assert float(_g(call=call)["color"]) == pytest.approx(float(fd), rel=1e-4)


@pytest.mark.parametrize("call", [True, False])
def test_vomma_matches_fd(call):
    h = 1e-5
    p = lambda iv: float(bsm_price(S, K, TAU, iv, call, R, Q))
    fd = (p(IV + h) - 2 * p(IV) + p(IV - h)) / h ** 2
    assert float(_g(call=call)["vomma"]) == pytest.approx(fd, rel=2e-3)


def test_call_put_share_third_order():
    c, p = _g(call=True), _g(call=False)
    for k in ("zomma", "color", "vomma"):
        assert float(c[k]) == pytest.approx(float(p[k]))


def test_vectorised_and_finite_at_tiny_tau():
    tau = np.array([1.0 / 102060, 0.001, 0.5])
    g = greeks(S, np.array([4900.0, 5000.0, 5100.0]), tau, np.array([0.1, 0.2, 0.3]), np.array([True, False, True]), 0.0, 0.0)
    for k in ("zomma", "color", "vomma"):
        assert g[k].shape == (3,) and np.isfinite(g[k]).all()
