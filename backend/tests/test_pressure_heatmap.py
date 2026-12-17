"""规格 1.3：时空对冲压力热力图引擎 + 服务 + 接口。合成数据、临时目录，0 units。"""
from __future__ import annotations

import asyncio
import base64
import threading
from datetime import date, datetime, timedelta

import httpx
import numpy as np
import pytest

from app.engine import pressure_heatmap as ph
from app.engine.clock import remaining_minutes
from app.engine.exposures import METRICS, Chain, q_hat
from app.engine.greeks import greeks
from app.main import create_app
from app.services import heatmap_service as hs
from app.services.heatmap_service import HeatmapService
from app.timeutil import ET, wall

S, R, Q = 700.0, 0.04, 0.012
D = date(2026, 12, 10)
OPEN = datetime(2026, 12, 10, 9, 30, tzinfo=ET)
EXPS = (D, date(2026, 12, 11), date(2026, 12, 18))


def _chain(spot=S, exps=EXPS, step=1.0, half=34, iv=0.18):
    rows = [(round(spot) + i * step, c, e) for e in exps for i in range(-half, half + 1) for c in (True, False)]
    K, call = np.array([x[0] for x in rows]), np.array([x[1] for x in rows])
    oi = np.where(call, 4000 * np.exp(-((K - spot - 10) / 8) ** 2), 5000 * np.exp(-((K - spot + 10) / 8) ** 2)) + 10
    n = len(K)
    return Chain(K, call, [x[2] for x in rows], iv + 0.0004 * (spot - K), oi, np.ones(n), np.ones(n), np.ones(n) * 1.1)


def _rem(ch, idx):
    at = OPEN + timedelta(minutes=idx)
    return np.array([remaining_minutes(e, at) for e in ch.expiry])


def _book(idx=60, spot=S, ch=None, of=True, **kw):
    ch = ch or _chain(spot)
    q = q_hat(ch, "naive")
    return ph.make_book(idx, spot, ch, _rem(ch, idx), q, q * 0.5 + 7 if of else None, D, **kw)


GRID = ph.price_grid(S, 0.18, 1.0)


# ---------------- 网格 ----------------
def test_price_grid_covers_three_sigma_on_strike_steps():
    half = 3 * S * 0.18 / np.sqrt(252)
    assert GRID[0] <= S - half < GRID[0] + 1 and GRID[-1] - 1 < S + half <= GRID[-1]
    g = ph.price_grid(6803.2, 0.12, 5.0)
    assert np.all(np.diff(g) == 5) and np.all(g % 5 == 0)
    assert ph.strike_step(np.array([680, 690, 695, 700, 705, 710.0]), 700) == 5
    for bad in ((0, .1, 1), (700, np.nan, 1), (700, .1, 0)):
        with pytest.raises(ValueError):
            ph.price_grid(*bad)


# ---------------- 三透镜公式（逐合约直译对照）----------------
def _direct(b, v, Sg, dt, s_now, elapsed, discrete=False):
    tau, tau0 = np.maximum((b.rem - dt) / 102060, 1 / 102060), np.maximum((b.rem - elapsed) / 102060, 1 / 102060)
    q = b.Q[:, v]
    g = greeks(Sg, b.strike, tau, b.iv, b.is_call, R, Q)
    d0 = greeks(s_now, b.strike, tau0, b.iv, b.is_call, R, Q)["delta"]
    m = np.isclose(b.strike, Sg) if discrete else np.ones(len(b), bool)
    return (np.sum((q * 100 * g["gamma"] * Sg ** 2 * .01)[m]), np.sum(-q * 100 * (g["delta"] - d0)) * Sg,
            np.sum(-q * 100 * g["charm"]) * (10 / 102060) * Sg, np.sum(q * 100 * g["speed"]) * Sg ** 3 * 1e-4,
            np.sum(-q * 100 * g["vanna"]) * .01 * Sg)


@pytest.mark.parametrize("v", range(4))
def test_lenses_match_spec_formula(v):
    b = _book()
    f = ph.fields(b, GRID, [0, 37, 330], R, Q)
    base = ph.standing_delta(b, S, 0, R, Q)
    for gi in (0, 12, len(GRID) // 2, len(GRID) - 1):
        for ci, dt in enumerate((0, 37, 330)):
            want = _direct(b, v, GRID[gi], dt, S, 0)
            got = (f[0, gi, v, ci], ph.delta_pressure(f[2, :, v], base[v], GRID)[gi, ci], f[3, gi, v, ci], f[4, gi, v, ci], f[5, gi, v, ci])
            assert got == pytest.approx(want, rel=1e-9, abs=1e-3)
            assert f[1, gi, v, ci] == pytest.approx(_direct(b, v, GRID[gi], dt, S, 0, discrete=True)[0], rel=1e-9, abs=1e-6)


def test_delta_pressure_is_zero_at_current_state():
    b = _book(spot=700.0)
    f = ph.fields(b, GRID, 0, R, Q)
    z = ph.delta_pressure(f[2, :, 0], ph.standing_delta(b, 700.0, 0, R, Q)[0], GRID)
    assert z[np.flatnonzero(GRID == 700.0)[0], 0] == pytest.approx(0, abs=1e-3)


def test_discrete_and_continuous_modes_differ():
    ch = _chain(exps=(D,), step=5.0, half=6)            # 行权价每 5 点，网格每 1 点
    f = ph.fields(_book(ch=ch), GRID, 0, R, Q)
    on = np.isin(GRID, ch.strike)
    assert np.all(f[1, ~on] == 0) and np.any(f[1, on, 0] != 0)
    assert np.all(f[0, ~on, 0] != 0)                    # 连续场处处有值
    assert not np.allclose(f[0, on, 0], f[1, on, 0])


def test_scope_0dte_is_subset():
    b = _book()
    only = b.take(b.rem <= 405 - 60)
    f, f0 = ph.fields(b, GRID, 0, R, Q), ph.fields(only, GRID, 0, R, Q)
    assert f[0, :, ph.variant("naive", "0dte")] == pytest.approx(f0[0, :, ph.variant("naive", "all")])
    assert np.any(np.abs(f[0, :, 0] - f[0, :, 1]) > 1)


def test_tau_floor_and_expired_contracts():
    b = _book(idx=390)
    f = ph.fields(b, GRID, [0, 14.5, 15, 60], R, Q)      # 16:15 结算：剩余 15 分钟
    assert np.isfinite(f).all()
    assert np.any(f[0, :, 1, 1] != 0) and np.all(f[0, :, 1, 2:] == 0)
    assert f[0, :, 1, 1] == pytest.approx(ph.fields(b, GRID, 14, R, Q)[0, :, 1, 0])   # τ 下界 1 分钟


# ---------------- 前瞻区 ----------------
def test_projection_matches_exact_and_freezes_positions():
    b = _book(idx=370)
    p = ph.project(b, GRID, 390, R, Q)
    assert p.shape == (len(ph.FIELDS), len(GRID), 4, 20)
    ex = ph.fields(b, GRID, np.arange(1, 21), R, Q)
    assert (np.abs(p - ex).max(axis=(1, 3)) / np.abs(ex).max(axis=(1, 3))).max() < 1e-4
    g0 = np.abs(p[0, :, 1]).max(axis=0)
    assert np.all(np.diff(g0) > 0)                       # 头寸冻结、τ 递减 → 0DTE 峰值 Γ 单调升高
    assert ph.project(b, GRID, 370, R, Q).shape[-1] == 0
    assert ph.project(b, GRID, 390, R, Q, cancelled=lambda: True) is None


def test_surface_shifts_sigma_and_is_anchored_at_spot():
    ks = np.linspace(-.05, .05, 11)
    surf = {"spot": S, "slices": [{"expiry": D.isoformat(), "F": S, "rmse_iv": .01, "points": [{"k": k} for k in ks],
                                   "essvi": {"theta": 5e-5, "rho": -.6, "psi": .02, "tau": 345 / 102060}},
                                  {"expiry": EXPS[1].isoformat(), "F": S, "rmse_iv": .2, "points": [{"k": 0}],
                                   "essvi": {"theta": 1, "rho": 0, "psi": 1, "tau": 1}}]}
    b = _book(surface=surf)
    assert len(b.surf) == 1                              # 拟合差的到期日不用
    s = ph.sigma_at_spot(b, np.array([[S], [S * 1.01]]))
    assert s[0] == pytest.approx(b.iv)
    has = b.surf_i >= 0
    assert np.any(np.abs(s[1][has] - b.iv[has]) > 1e-4) and np.all(s[1][~has] == b.iv[~has])
    assert np.isfinite(ph.fields(b, GRID, [0, 300], R, Q)).all()


def test_bad_input_is_dropped_not_propagated():
    ch = _chain()
    ch.iv[:5] = [np.nan, 0, -1, np.inf, .2]
    q = q_hat(ch, "naive")
    q[4] = np.nan
    b = ph.make_book(60, S, ch, _rem(ch, 60), q, None, D)
    assert len(b) == len(ch) - 5 and not b.has_orderflow
    assert np.isfinite(ph.fields(b, GRID, 0, R, Q)).all()
    assert ph.make_book(60, S, ch, _rem(ch, 60), q * 0, None, D) is None
    assert ph.make_book(60, np.nan, ch, _rem(ch, 60), q, None, D) is None


# ---------------- 归一化 ----------------
def test_normalization_bounds_and_mix():
    Z = np.array([[10.0, 0, np.nan, 4], [-20, 0, np.nan, 2]])
    C, used = ph.normalize(Z)                            # 无 20 日历史：只用当期截面
    assert not used.any() and C[:, 0] == pytest.approx([.5, -1]) and np.all(C[:, 1] == 0) and np.isnan(C[:, 2]).all()
    C, used = ph.normalize(Z, np.array([60.0, 5, 5, np.nan]))
    assert C[:, 0] == pytest.approx([10 / 40, -20 / 40]) and used.tolist() == [True, True, True, False]
    assert C[0, 3] == pytest.approx(1)
    C, _ = ph.normalize(Z, np.zeros(4))                  # 历史极小 → 截断在 ±1
    assert C[:, 0] == pytest.approx([1, -1]) and np.nanmax(np.abs(C)) <= 1


def test_baseline_needs_twenty_days():
    day = np.full((4, 4, 391), np.nan)
    day[..., ::10] = 2.0
    assert ph.baseline_mean([day] * 19) is None
    z = ph.baseline_mean([day] * 10 + [day * 3] * 10)
    assert z == pytest.approx(4.0)                       # 10 分钟节点之间线性补
    gap = day.copy()
    gap[..., 100:200] = np.nan
    z = ph.baseline_mean([day] * 19 + [gap])
    assert np.isnan(z[0, 0, 150]) and z[0, 0, 50] == pytest.approx(2)


def test_vex_direction():
    d = ph.vex_direction(np.array([[100.0, 110, 110.1, np.nan, 5], [0, -50, 60, np.nan, 5]]))
    assert d.tolist() == [[0, 1, 0, 0, 0], [0, -1, 1, 0, 0]]


# ---------------- 服务 ----------------
class _Bars:
    def bars(self, t, day):
        d0 = wall(OPEN)
        return [{"time": d0 + 60 * (i + 1), "open": S - 1, "high": S + 2, "low": S - 2, "close": S} for i in range(390)]


class _Expo:
    def __init__(self):
        self.f, self.ready, self.replayed = None, False, []

    def put(self, idx, *, of=True, live=True, spot=S, sec=5):
        ch = _chain()
        q = q_hat(ch, "naive")
        ks = np.unique(ch.strike)
        data = np.arange(len(METRICS))[:, None] * np.ones(len(ks))
        self.f = {"ts": (OPEN + timedelta(minutes=idx, seconds=sec)).timestamp(), "day": D.isoformat(), "spot": spot, "live": live,
                  "r": R, "q": Q, "scopes": {"all": {"strikes": ks, "data": {"naive:oi": data, "orderflow": data}}},
                  "inputs": {"clean": ch, "raw": ch, "Q": {"naive": q, "orderflow": q * .5 if of else None}}}
        return self.f

    def latest_frame(self, t):
        return self.f

    def positions_ready(self, t):
        return self.ready

    def replay_marks(self, t, day, marks, on_frame, stop):
        self.replayed.append(marks)
        for m in marks:
            if m >= OPEN + timedelta(minutes=30):        # 更早没有成交
                on_frame(m, self.put(round((m - OPEN).total_seconds() / 60), live=True) | {"rebuilt": True})
        self.f = None
        return True


def _svc(settings, now, expo=None):
    s = settings.model_copy(update={"TICKERS": ["SPY"]})
    expo = expo or _Expo()
    return HeatmapService(s, None, expo, _Bars(), now_fn=lambda: now[0]), expo


def _mat(v, k="Z", dt="<f4"):
    return np.frombuffer(base64.b64decode(v[k]), dt).reshape(v["grid"]["n"], len(v["cols"]))


def test_service_history_forward_split_and_restart(settings):
    now = [OPEN + timedelta(minutes=1, seconds=6)]
    svc, expo = _svc(settings, now)
    assert svc.tick("SPY") is False and svc.view("SPY")["status"] == "pending"
    for i in (1, 2, 3, 30):                              # 4–12 沿用第 3 分钟，13–29 缺口 → 插值桥接
        now[0] = OPEN + timedelta(minutes=i, seconds=6)
        expo.put(i)
        assert svc.tick("SPY") is True
        assert svc.tick("SPY") is False                  # 同一分钟不重算
    v = svc.view("SPY", lens="gamma")
    assert v["status"] == "ok" and v["live"] and v["now_idx"] == 30 and v["cols"][-1] == 390
    assert v["src"][:4] == [0, 1, 1, 1] and set(v["src"][4:13]) == {hs.REBUILT} and set(v["src"][13:30]) == {hs.BRIDGED}
    assert v["src"][30] == 1 and set(v["src"][31:]) == {hs.FORWARD}
    Z, C = _mat(v), _mat(v, "C")
    assert np.isfinite(Z[:, 13:30]).all() and np.isfinite(Z[:, 30:]).all() and np.nanmax(np.abs(C)) <= 1
    assert v["baseline"] == {"days": 0, "need": 20, "used": False} and v["quality"]["missing"] == 1
    assert v["grid"]["open"] == S - 1 and v["grid"]["open_source"] == "bar"
    b = svc._days["SPY"].books[30]
    want = ph.fields(b, svc._days["SPY"].grid, [0, 60], R, settings.div_yield("SPY"))[0, :, ph.variant("orderflow", "all")]
    assert Z[:, 30] == pytest.approx(want[:, 0], rel=1e-4) and Z[:, 90] == pytest.approx(want[:, 1], rel=1e-4)
    assert len(v["candles"]) == 31 and max(v["strikes"]["strike"]) <= v["grid"]["lo"] + v["grid"]["n"]
    t10 = svc.view("SPY", granularity=10)
    assert t10["cols"] == list(range(0, 391, 10)) and _mat(t10)[:, 9] == pytest.approx(Z[:, 90])
    disc = svc.view("SPY", mode="discrete_strike")
    assert disc["mode_applied"] == "discrete_strike" and not np.allclose(_mat(disc)[:, 30], Z[:, 30])
    assert svc.view("SPY", lens="charm", mode="discrete_strike")["mode_applied"] == "continuous_chain"
    for lens in ph.LENSES:
        for scope in ph.SCOPES:
            for model in ph.MODELS:
                assert svc.view("SPY", lens=lens, scope=scope, model=model)["status"] == "ok"
    for bad in ({"lens": "x"}, {"granularity": 5}, {"at": "9:30"}, {"at": "10:05"}, {"at": "16:10"}):
        with pytest.raises(ValueError):
            svc.view("SPY", **bad)
    svc.save()
    again, e2 = _svc(settings, now)                      # 重启：从磁盘续
    assert again.tick("SPY") is True
    assert _mat(again.view("SPY")) == pytest.approx(Z, nan_ok=True)


def test_service_replay_is_queued_not_computed_in_request(settings):
    now = [OPEN + timedelta(minutes=60, seconds=6)]
    svc, expo = _svc(settings, now)
    for i in (20, 60):
        expo.put(i, spot=S + i / 60)
        svc.tick("SPY")
    assert svc.view("SPY", at="10:10")["status"] == "no_snapshot"
    assert svc.view("SPY", at="12:00")["status"] == "no_snapshot"
    assert svc.view("SPY", at="10:30")["replay"] is False
    assert svc.view("SPY", at="09:50")["status"] == "computing" and svc.view("SPY", at="09:50")["status"] == "computing"
    assert len(svc._queue) == 1
    svc.run_replays()
    v = svc.view("SPY", at="09:50")
    assert v["status"] == "ok" and v["replay"] and not v["live"] and v["now_idx"] == 20 and set(v["src"][21:]) == {3}
    assert len(v["candles"]) == 20 and v["spot"] == pytest.approx(S + 20 / 60)


def test_service_warming_and_orderflow_upgrade(settings):
    now = [OPEN + timedelta(minutes=5, seconds=6)]
    svc, expo = _svc(settings, now)
    expo.put(5, of=False)
    svc.tick("SPY")
    assert svc.view("SPY")["status"] == "warming" and svc.view("SPY", model="naive")["status"] == "ok"
    expo.put(5, of=True, sec=20)
    assert svc.tick("SPY") and svc.view("SPY")["status"] == "ok"


def test_service_fills_gaps_once_and_closed_view(settings):
    now = [datetime(2026, 12, 10, 20, 0, tzinfo=ET)]
    svc, expo = _svc(settings, now)
    assert svc.fill("SPY") == 0                          # 头寸未就绪
    expo.ready = True
    n = svc.fill("SPY")
    assert n == 37 and len(expo.replayed) == 1           # 10:00 … 16:00
    v = svc.view("SPY")
    assert v["status"] == "ok" and not v["live"] and v["now_idx"] == 390 and hs.FORWARD not in v["src"]
    assert v["quality"]["rebuilt"] == 361 and v["quality"]["missing"] == 30
    assert svc.fill("SPY") == 0
    again, e2 = _svc(settings, now)
    e2.ready = True
    assert again.fill("SPY") == 0 and not e2.replayed    # 重启不重复读成交
    h = svc.health()["tickers"]["SPY"]
    assert h["ready"] and h["rebuilt"] == 37 and h["now"] == "16:00"


def test_service_uses_twenty_day_baseline(settings):
    now = [OPEN + timedelta(minutes=5, seconds=6)]
    p = settings.data_root / "cache" / "heatmap_v2" / "SPY" / "peaks"
    p.mkdir(parents=True)
    d, n = D, 0
    while n < 20:
        d -= timedelta(days=1)
        np.save(p / f"{d}.npy", np.full((4, 4, 391), 1e12, dtype=np.float32))
        n += 1
    svc, expo = _svc(settings, now)
    expo.put(5)
    svc.tick("SPY")
    v = svc.view("SPY")
    assert v["baseline"]["used"] and v["baseline"]["days"] == 20
    Z, C = _mat(v)[:, 5], _mat(v, "C")[:, 5]
    assert C == pytest.approx(Z / (.5 * np.abs(Z).max() + .5e12), rel=1e-4)


async def test_api_contract(settings, monkeypatch):
    app = create_app(settings, start_sources=False)
    async with app.router.lifespan_context(app):
        svc = app.state.heatmap
        expo = _Expo()
        monkeypatch.setattr(svc, "expo", expo)
        monkeypatch.setattr(svc, "klines", _Bars())
        monkeypatch.setattr(svc, "now_fn", lambda: OPEN + timedelta(minutes=30, seconds=9))
        expo.put(30)
        th = threading.Thread(target=svc.tick, args=("SPY",))
        th.start()
        th.join()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            r = await c.get("/api/pressure-map", params={"ticker": "SPY", "lens": "delta_pressure", "scope": "0dte", "granularity": 10})
            assert r.status_code == 200 and r.json()["status"] == "ok" and "冻结" in r.json()["limitation"]
            assert (await c.get("/api/pressure-map", params={"ticker": "SPY", "lens": "zzz"})).status_code == 400
            assert (await c.get("/api/pressure-map", params={"ticker": "QQQ"})).json()["status"] == "pending"
            h = (await c.get("/api/health")).json()
            assert h["pressure_map"]["tickers"]["SPY"]["ready"] is True
            assert h["nightwatch_units"]["used"] == 0
            await asyncio.sleep(0.05)
            assert app.state.hub.latest("pressure:SPY")["ticker"] == "SPY"


def test_etf_charm_ten_minutes_only():
    from app.engine.exposures import compute_chain_exposures
    b = _book()
    b.mins_per_year = 98280
    f = ph.fields(b, np.array([S]), [0], R, Q)
    ref = compute_chain_exposures(S, b.strike, b.rem/98280, R, Q, b.iv, b.is_call, b.Q[:, 0],
                                  mins_per_year=98280, charm_dt_mins=10., ln_max=None)
    assert f[3, 0, 0, 0] == pytest.approx(sum(ref['chex_15m_usd']))


# ---------------- 方案 A：实时最新列 / 方案 C：增量协议 ----------------
def _live(svc, t="SPY"):
    svc._last_live.clear()
    return svc.live_refresh(t)


def _primed(settings, minute=30):
    now = [OPEN + timedelta(minutes=minute, seconds=6)]
    svc, expo = _svc(settings, now)
    for i in (1, 2, minute):
        now[0] = OPEN + timedelta(minutes=i, seconds=6)
        expo.put(i)
        svc.tick("SPY")
    return svc, expo, now


def test_live_column_follows_spot_without_archive(settings):
    svc, expo, now = _primed(settings)
    v0 = svc.view("SPY", lens="delta_pressure")
    now[0] = OPEN + timedelta(minutes=30, seconds=40)
    expo.put(30, spot=S + 3.0, sec=39)
    n_books = len(svc._days["SPY"].books)
    assert _live(svc) is True
    assert len(svc._days["SPY"].books) == n_books                 # 没有新归档，也没碰磁盘
    v1 = svc.view("SPY", lens="delta_pressure")
    assert v1["version"] > v0["version"] and v1["spot"] == pytest.approx(S + 3.0) and v1["now_idx"] == 30
    Z0, Z1 = _mat(v0), _mat(v1)
    assert not np.allclose(Z0[:, 30], Z1[:, 30])                  # Delta Pressure 的基准随 Spot 变 → 最新列变
    assert Z0[:, :30] == pytest.approx(Z1[:, :30], nan_ok=True)   # 历史列 / 前瞻列不动
    assert Z0[:, 31:] == pytest.approx(Z1[:, 31:], nan_ok=True)
    d = svc._days["SPY"]
    b = svc._book_of("SPY", d, 30, expo.f, S + 3.0, rebuilt=False)
    q = settings.div_yield("SPY")
    f = ph.fields(b, d.grid, 0.0, R, q)[..., 0]
    want = -(f[2] - ph.standing_delta(b, b.spot, 0.0, R, q)[None, :]) * d.grid[:, None]
    assert Z1[:, 30] == pytest.approx(want[:, ph.variant("orderflow", "all")], rel=1e-4)   # 与同一 Book 的直接精算一致
    g0, g1 = _mat(svc.view("SPY")), _mat(svc.view("SPY"))
    assert g0[:, 30] == pytest.approx(g1[:, 30], nan_ok=True)     # Gamma 与 Spot 无关（只随 Q̂ / IV 变）


def test_live_column_skips_new_minute_and_stale_frame(settings):
    svc, expo, now = _primed(settings)
    expo.put(31)                                                  # 跨分钟：交给 tick 归档 + 整图
    now[0] = OPEN + timedelta(minutes=31, seconds=8)
    assert _live(svc) is False
    now[0] = OPEN + timedelta(minutes=30, seconds=59)
    expo.put(30, sec=1)                                           # 帧已停更 58s
    assert _live(svc) is False


@pytest.mark.parametrize("lens", ph.LENSES)
@pytest.mark.parametrize("g", (1, 10))
def test_since_delta_equals_full(settings, lens, g):
    svc, expo, now = _primed(settings, minute=30 if g == 1 else 40)
    idx = 30 if g == 1 else 40
    kw = dict(lens=lens, granularity=g)
    v0 = svc.view("SPY", **kw)
    now[0] = OPEN + timedelta(minutes=idx, seconds=40)
    expo.put(idx, spot=S + 2.5, sec=39)
    assert _live(svc)
    d = svc.view("SPY", since=v0["version"], **kw)
    full = svc.view("SPY", **kw)
    assert d["delta"] is True and d["version"] == full["version"] and d["pos"] == [idx // g]
    Z, C, SP, VX = (x.copy() for x in (_mat(v0), _mat(v0, "C"), _mat(v0, "speed"), _mat(v0, "vex_dir", "i1")))
    p = d["pos"][0]
    for a, key, dt in ((Z, "Z", "<f4"), (C, "C", "<f4"), (SP, "speed", "<f4"), (VX, "vex_dir", "i1")):
        a[:, p] = np.frombuffer(base64.b64decode(d[key]), dt)
    assert Z == pytest.approx(_mat(full), nan_ok=True) and C == pytest.approx(_mat(full, "C"), nan_ok=True)
    assert SP == pytest.approx(_mat(full, "speed"), nan_ok=True)
    assert (VX == _mat(full, "vex_dir", "i1")).all()
    src = np.array(v0["src"]); src[p] = d["src"][0]
    assert src.tolist() == full["src"]
    assert d["spot"] == full["spot"] and d["strikes"] == full["strikes"] and d["candles"] == full["candles"]
    assert len(d["Z"]) < len(full["Z"]) / 20                      # 增量体积远小于整图


def test_since_falls_back_to_full(settings):
    svc, expo, now = _primed(settings)
    v0 = svc.view("SPY")
    assert "delta" not in svc.view("SPY", since=v0["version"] + 99)       # 版本不识别（如服务重启）→ 整图
    assert "delta" not in svc.view("SPY", since=v0["version"], at="09:50")        # 回放永远整图
    now[0] = OPEN + timedelta(minutes=31, seconds=6)
    expo.put(31)
    assert svc.tick("SPY")                                                # 新分钟整图重算 → base 前移
    f = svc.view("SPY", since=v0["version"])
    assert "delta" not in f and f["base"] > v0["version"] and f["now_idx"] == 31
    again = svc.view("SPY", since=f["version"])
    assert again["delta"] is True and again["pos"] == []                  # 无新实时列：只带标量
    for bad in ({"lens": "x"}, {"granularity": 5}):
        with pytest.raises(ValueError):
            svc.view("SPY", since=1, **bad)


def test_threaded_service_archives_to_disk_and_flushes_on_stop(settings):
    now = [OPEN + timedelta(minutes=3, seconds=6)]
    svc, expo = _svc(settings, now)
    expo.put(3)
    svc.start()
    try:
        for _ in range(100):
            if svc.view("SPY")["status"] == "ok":
                break
            threading.Event().wait(0.1)
        assert svc.view("SPY")["status"] == "ok"
        assert svc.is_active("SPY") and svc.health()["tickers"]["SPY"]["active"] is True
    finally:
        svc.stop()
    assert (svc.dir / "SPY" / D.isoformat() / "003.npz").is_file()        # stop() 把待写快照落完
    assert not list((svc.dir / "SPY" / D.isoformat()).glob("*.tmp"))
    again, _ = _svc(settings, now)
    assert again.tick("SPY") is True and 3 in again._days["SPY"].books    # 能从落盘恢复


def test_build_in_worker_does_not_stall_event_loop(settings, monkeypatch):
    """整图重算在工作线程里跑、分块让出 GIL：同进程事件循环的最大延迟要小。"""
    import sys
    import time
    orig = _chain
    exps = EXPS + tuple(D + timedelta(days=k) for k in (14, 21, 28, 35, 49, 63))
    monkeypatch.setattr(sys.modules[__name__], "_chain", lambda *a, **k: orig(*a, **{**k, "half": 120, "exps": exps}))
    now = [OPEN + timedelta(minutes=2, seconds=6)]
    svc, expo = _svc(settings, now)
    expo.put(2)
    svc.tick("SPY")                                              # 先定网格 / 首个 Book

    async def run() -> tuple[float, float]:
        lag = [0.0]
        stop = asyncio.Event()

        async def beat():
            while not stop.is_set():
                t0 = time.perf_counter()
                await asyncio.sleep(0.005)
                lag[0] = max(lag[0], time.perf_counter() - t0 - 0.005)

        hb = asyncio.create_task(beat())
        await asyncio.sleep(0.05)
        now[0] = OPEN + timedelta(minutes=3, seconds=6)
        expo.put(3)
        t0 = time.perf_counter()
        await asyncio.get_running_loop().run_in_executor(None, svc.tick, "SPY")
        dur = time.perf_counter() - t0
        stop.set()
        await hb
        return lag[0], dur

    svc._wth = threading.current_thread()                        # 让 _yield_cancel 生效（工作线程模式）
    lag, dur = asyncio.run(run())
    print(f"build {dur * 1000:.0f} ms, loop_lag_max {lag * 1000:.0f} ms")
    assert svc.view("SPY")["now_idx"] == 3
    assert lag < 0.25
