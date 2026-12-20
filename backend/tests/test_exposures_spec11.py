"""规格 1.1：统一敞口算子、Naive / Orderflow 头寸递推、0DTE 基数、10/30/60 分钟快照。临时库，0 units。"""
from __future__ import annotations

import json
import math
from datetime import date, datetime, timedelta

import httpx
import numpy as np
import pytest

from app.bus import Hub
from app.db.sqlite_store import SqliteStore
from app.engine import positions as ps
from app.engine.clock import YEAR_MIN, tau_years
from app.engine.exposures import METRICS, Chain, compute_chain_exposures, exposures
from app.engine.greeks import greeks
from app.main import create_app
from app.services.exposure_service import ExposureService, prev_trading_day
from app.services.orderflow_service import FLOW_DDL
from app.timeutil import ET

S, R, Q = 700.0, 0.04, 0.012
D0, D1 = date(2026, 12, 9), date(2026, 12, 10)   # 周三、周四
EXP = date(2026, 12, 18)


def _ref(S, K, tau, r, q, iv, call, Qd):
    """规格原文公式的独立标量实现（不复用项目代码）。"""
    M = 100.0
    tau = max(tau, 1 / 102060)
    sq = iv * math.sqrt(tau)
    d1 = (math.log(S / K) + (r - q + iv * iv / 2) * tau) / sq
    d2 = d1 - sq
    N = lambda x: 0.5 * math.erfc(-x / math.sqrt(2))  # noqa: E731
    ph, dq = math.exp(-d1 * d1 / 2) / math.sqrt(2 * math.pi), math.exp(-q * tau)
    delta = dq * N(d1) if call else -dq * N(-d1)
    gamma = dq * ph / (S * sq)
    vanna = -dq * ph * d2 / iv
    common = dq * ph * (2 * (r - q) * tau - d2 * sq) / (2 * tau * sq)
    charm = (q * dq * N(d1) if call else -q * dq * N(-d1)) - common
    speed = -(gamma / S) * (d1 / sq + 1)
    o = {"dex_shares": -Qd * M * delta, "gex_shares_1pct": Qd * M * gamma * 0.01 * S, "gex_shares_1pt": Qd * M * gamma,
         "vex_shares": -Qd * M * vanna * 0.01, "chex_15m_shares": -Qd * M * charm * 15 / 102060,
         "chex_1d_shares": -Qd * M * charm / 252, "spex_usd": Qd * M * speed * S ** 3 * 1e-4}
    o |= {"dex_usd": o["dex_shares"] * S, "gex_usd_1pct": Qd * M * gamma * S * S * 0.01,
          "gex_usd_1pt": Qd * M * gamma * S, "vex_usd": o["vex_shares"] * S,
          "chex_15m_usd": o["chex_15m_shares"] * S, "chex_1d_usd": o["chex_1d_shares"] * S}
    return o


@pytest.mark.parametrize("day, close_hour", [(date(2026, 12, 18), 16), (date(2026, 11, 27), 13)])
def test_pm_0dte_clock_uses_session_close(day, close_hour):
    close = datetime(day.year, day.month, day.day, close_hour, tzinfo=ET)
    assert tau_years(day, close - timedelta(minutes=2), pm_0dte=True) == pytest.approx(2 / YEAR_MIN)
    assert tau_years(day, close, pm_0dte=True) == 0.0


def test_operator_matches_spec_formulas():
    rng = np.random.default_rng(1)
    n = 60
    K, tau = rng.uniform(600, 800, n), rng.uniform(0, 0.2, n)
    tau[:5] = 0.0  # τ 下界
    iv, call, Qd = rng.uniform(0.1, 0.6, n), rng.random(n) > 0.5, rng.uniform(-5000, 5000, n)
    K[:5] = [699, 700, 700.5, 701, 700]
    out = compute_chain_exposures(S, K, tau, R, Q, iv, call, Qd)
    assert set(METRICS) <= set(out)
    for i in range(n):
        ref = _ref(S, K[i], tau[i], R, Q, iv[i], bool(call[i]), Qd[i])
        for m in METRICS:
            assert out[m][i] == pytest.approx(ref[m], rel=1e-9, abs=1e-6), (i, m)


def test_operator_filters_never_diverge():
    K = np.array([700, 700, 1100, 450, 700, 700, 0.0])
    bid = np.array([1.0, 0.0, 1.0, 1.0, 1.0, np.nan, 1.0])
    iv = np.array([0.2, 0.2, 0.2, 0.2, 0.0, 0.2, 0.2])
    with np.errstate(all="raise"):
        out = compute_chain_exposures(S, K, 0.0, R, Q, iv, True, 100.0, bid=bid)
    assert out["valid"].tolist() == [True] + [False] * 6
    for m in METRICS:
        assert np.isfinite(out[m]).all() and (out[m][1:] == 0).all() and out[m][0] != 0
    with pytest.raises(ValueError):
        compute_chain_exposures(0.0, K, 0.1, R, Q, iv, True, 1.0)


def test_sign_convention():
    long_, short = (compute_chain_exposures(S, [700.0], 0.02, R, Q, [0.2], [True], [x]) for x in (10.0, -10.0))
    assert long_["gex_usd_1pct"][0] > 0 > short["gex_usd_1pct"][0]      # 做市商净多 Γ → 涨卖跌买
    assert long_["dex_shares"][0] < 0 < short["dex_shares"][0]          # 多 Call → 空正股对冲


def test_open_probability_spec_branches():
    p, eta = ps.open_probability(500, 100, 100, 0.3, 10, 100, 1)        # 超过 OI+此前成交 → 必有新开
    assert p == pytest.approx(0.6 + 0.4 * 0.75) and eta == pytest.approx(2 * p - 1)
    voi = 0.20 * math.tanh(110 / 1050 - 1)
    assert ps.open_probability(10, 1000, 100, 0.3, 10, 100, 1)[0] == pytest.approx(0.5 + voi + 0.12 + 0.08 + 0.05)
    assert ps.open_probability(10, 1000, 100, 0.9, 0, 340, -1)[0] == pytest.approx(0.05)   # 0DTE 尾盘 + 深实值 → 下限
    assert ps.open_probability(10, 1000, 100, None, 4, 100, 1, 30)[0] == pytest.approx(0.5 + voi + 0.05 + 0.10)


def _row(uid, *, day=D1, hh=15, right="C", k=700.0, n=100, px=2.0, oi=1000, sv=None, exp=EXP, root="SPY", **kw):
    """默认：客户在 ask 主动买入；15 点 UTC = 10:00 ET。"""
    return {"aggregate_id": uid, "kind": "order", "occurred_at": f"{day}T{hh}:00:00Z", "ticker": "SPY",
            "contract_symbol": f"O:{root}{exp:%y%m%d}{right}{int(k * 1000):08d}", "expiration": exp.isoformat(),
            "right": right, "strike": k, "contracts": n, "avg_fill_usd": px, "nbbo_bid_usd": 1.0, "nbbo_ask_usd": 2.0,
            "underlying_price_usd": S, "min_iv_pct": 0.2, "max_iv_pct": 0.2, "open_interest": oi,
            "session_volume": sv if sv is not None else n, "leg_count": 0, "contains_stock_leg": False, **kw}


def _feed(st, *rows):
    for r in rows:
        st.ingest(ps_print(r), r["open_interest"], r["session_volume"], r=R, q=Q)


def ps_print(r):
    from app.engine.orderflow import print_from_nightwatch
    return print_from_nightwatch(r)


def _chain(ks=(690.0, 700.0, 710.0), oi=1000.0, exp=EXP, vol=50.0):
    K = np.repeat(ks, 2)
    n = len(K)
    return Chain(K.astype(float), np.array([True, False] * len(ks)), [exp] * n, np.full(n, 0.2), np.full(n, float(oi)),
                 np.full(n, vol), np.full(n, 1.0), np.full(n, 1.2))


def test_recursion_hand_computed_and_revision():
    st = ps.DayPositions("SPY", D1)
    _feed(st, _row("a"))
    tau = tau_years(EXP, datetime(2026, 12, 10, 10, 0, tzinfo=ET))
    dl = abs(float(greeks(S, 700.0, tau, 0.2, True, R, Q)["delta"]))
    _, eta = ps.open_probability(100, 1000, 0, dl, 8, 30, 1)
    pos = ps.dealer_positions(_chain(), st, today=D1)
    i = 2  # 700 Call
    assert pos["orderflow"][i] == pytest.approx(1000 - 100)   # 客户买 → 做市商卖
    assert pos["naive:oi"][i] == 1000 and pos["naive:oi"][i + 1] == -1000
    before = st.by_key()[(EXP, True, 700.0)].copy()
    _feed(st, _row("a"))                                                       # 同一单重放 / 修订：不重复计
    assert st.by_key()[(EXP, True, 700.0)] == pytest.approx(before)
    _feed(st, _row("b", px=1.0))                                               # 打 bid → 客户卖 → 做市商买
    assert st.by_key()[(EXP, True, 700.0)][2] < before[2]
    live = 1000 + st.by_key()[(EXP, True, 700.0)][1]
    assert ps.dealer_positions(_chain(), st, today=D1)["orderflow"][i] <= live  # 上界 = OI_live
    _feed(st, _row("s", contains_stock_leg=True), _row("m", leg_count=2), _row("n", hh=13))
    assert {k: v for k, v in st.counts.items() if k.startswith("skip")} == {
        "skip_stock_leg": 1, "skip_multi_leg": 1, "skip_non_rth": 1}


def test_cross_revision_removes_previously_booked_flow():
    st = ps.DayPositions("SPY", D1)
    _feed(st, _row("cross"))
    assert st.by_key()[(EXP, True, 700.0)][2] > 0
    _feed(st, _row("cross") | {"cond": "c"})
    assert st.by_key()[(EXP, True, 700.0)][2] == 0
    assert st.counts["skip_cross"] == 1


def test_scalar_delta_and_tau_match_engine():
    st = ps.DayPositions("SPY", D1)
    for exp in (D1, date(2026, 12, 11), EXP, date(2027, 1, 15)):
        for hh, mm in ((9, 30), (12, 17), (16, 14)):
            ts = datetime(2026, 12, 10, hh, mm, tzinfo=ET)
            assert st._tau(exp, ts) == pytest.approx(tau_years(exp, ts, 98280), rel=1e-12)
    for call in (True, False):
        assert ps._delta_scalar(S, 712.0, 0.03, 0.21, call, R, Q) == pytest.approx(
            float(greeks(S, 712.0, 0.03, 0.21, call, R, Q)["delta"]), rel=1e-10)


def test_clipping_and_projection():
    assert ps.project_q0(np.array([600.0, -600.0, 50.0]), np.array([1000.0, 100.0, 0.0]),
                         np.array([500.0, 400.0, 30.0])).tolist() == [300.0, -400.0, 30.0]
    live, q = ps.live_position(np.array([1000.0, 1000.0]), np.array([1000.0, 1000.0]), np.array([-2500.0, 200.0]),
                               np.array([0.0, 5000.0]))
    assert live.tolist() == [0.0, 1200.0] and q.tolist() == [0.0, -1200.0]     # OI 不为负；|Q̂| ≤ OI_live


def test_zero_dte_bases():
    st = ps.DayPositions("SPY", D1)
    _feed(st, _row("z", exp=D1, n=5000, sv=5000))                               # 远超 OI → 大量新开
    ch = _chain(exp=D1)
    pos = ps.dealer_positions(ch, st, today=D1)
    assert pos["naive:volume"][2] == 5000 and pos["naive:volume"][3] == -50     # 成交量取两源较新者
    assert pos["naive:synthetic_oi"][2] > 1000 and pos["naive:synthetic_oi"][0] == 1000
    far = ps.dealer_positions(_chain(), st, today=D1)
    assert far["naive:volume"].tolist() == far["naive:oi"].tolist()             # 非 0DTE 不换基数


def test_same_key_two_roots_not_double_counted():
    st = ps.DayPositions("SPY", D1)
    _feed(st, _row("a"))
    one = ps.dealer_positions(_chain(), st, today=D1)
    c = _chain()
    two = Chain(*(np.concatenate([x, x]) for x in (c.strike, c.is_call)), c.expiry * 2,
                *(np.concatenate([x, x]) for x in (c.iv, c.oi, c.volume, c.bid, c.ask)))
    pos = ps.dealer_positions(two, st, today=D1)
    assert (2000 - pos["orderflow"][[2, 8]].sum()) == pytest.approx(1000 - one["orderflow"][2])


# ---------------- 服务 ----------------
class _ChainStub:
    def delta_lookup(self, *a):
        return None


def _insert(db, rows):
    db.submit(lambda c: [c.execute(x) for x in FLOW_DDL]).result()
    db.submit_many("INSERT OR REPLACE INTO flow_live VALUES(?,?,?,?,?)",
                   [(r["aggregate_id"], r["occurred_at"][:10], "SPY", r["occurred_at"], json.dumps(r)) for r in rows])
    db.submit(lambda c: None).result()


class _Clock:
    def __init__(self, *a):
        self.t = datetime(*a, tzinfo=ET)

    def __call__(self):
        return self.t


@pytest.fixture
def svc_env(settings, tmp_path):
    db = SqliteStore(tmp_path / "f.db").start()
    s = settings.model_copy(update={"TICKERS": ["SPY"]})
    clock = _Clock(2026, 12, 10, 11, 0)
    mk = lambda: ExposureService(s, Hub(), db, _ChainStub(), now_fn=clock, throttle_s=0)  # noqa: E731
    yield mk, db, clock
    db.close()


async def test_service_eod_projection_snapshots_and_restart(svc_env):
    mk, db, clock = svc_env
    _insert(db, [_row("p", day=D0, n=800), _row("t1")])
    a = mk()
    assert a.view("SPY")["status"] == "pending"
    await a.on_chain("SPY", _chain(), S, {}, clock.t)
    a.tick("SPY")
    v = a.view("SPY", model="orderflow")
    # 前一交易日的成交先补算出收盘估计 → 当日 Q̂(0) 用投影，不是 Naive
    assert prev_trading_day(D1) == D0 and v["calibration"]["init"] == "eod" and v["calibration"]["contracts_calibrated"] == 1
    assert v["status"] == "ok" and v["history"] == {"10m": None, "30m": None, "60m": None}
    st0 = ps.DayPositions("SPY", D0)
    _feed(st0, _row("p", day=D0, n=800))
    st1 = ps.DayPositions("SPY", D1, base=st0.eod_estimate())
    _feed(st1, _row("t1"))
    c = _chain()
    want = exposures(c, S, ps.dealer_positions(c, st1, today=D1)["orderflow"],
                     np.array([tau_years(e, clock.t, 98280) for e in c.expiry]), r=R, q=Q, mins_per_year=98280)
    assert v["by_strike"]["strike"] == [690, 700, 710]
    assert v["by_strike"]["values"] == pytest.approx(want["by_strike"]["gex_usd_1pct"].tolist())

    vals = {0: v["by_strike"]["values"]}
    for m in range(1, 62):
        clock.t += timedelta(minutes=1)
        if m == 30:
            _insert(db, [_row("t2", hh=16, n=900, sv=1000)])
        a.tick("SPY")
        vals[m] = a.view("SPY", model="orderflow")["by_strike"]["values"]
    h = a.view("SPY", model="orderflow")["history"]
    for k, back in (("10m", 10), ("30m", 30), ("60m", 60)):
        assert h[k]["values"] == pytest.approx(vals[61 - back])
    assert vals[29][1] != pytest.approx(vals[30][1], rel=1e-3)                  # 新成交改变了 700 档
    a.save()

    b = mk()                                                                    # 重启：快照环与游标都在
    b._load_frames("SPY")
    assert b.view("SPY", model="orderflow")["history"]["60m"] is not None
    assert b.state("SPY", clock.t).cursor == a._state["SPY"].cursor and b._state["SPY"].base
    clock.t = datetime(2026, 12, 10, 20, 0, tzinfo=ET)                          # 盘后：终态 = 盘中最后一帧
    await b.on_chain("SPY", _chain(oi=5), S, {}, clock.t)
    b.tick("SPY")
    w = b.view("SPY", model="orderflow")
    assert w["replay"]["day"] == "2026-12-10" and w["by_strike"]["values"] == pytest.approx(vals[61])


async def test_service_gap_day_falls_back_to_naive(svc_env):
    mk, db, clock = svc_env
    _insert(db, [_row("old", day=date(2026, 12, 8), n=800)])                   # 隔了一天没记录 → 不沿用
    a = mk()
    await a.on_chain("SPY", _chain(), S, {}, clock.t)
    a.tick("SPY")
    v = a.view("SPY", model="orderflow")
    assert v["calibration"]["init"] == "naive" and v["calibration"]["coverage"] is None
    assert v["by_strike"]["values"] == pytest.approx(a.view("SPY")["by_strike"]["values"])
    assert a.view("SPY", scope="0dte")["status"] == "no_0dte"
    with pytest.raises(ValueError):
        a.view("SPY", metric="x")


async def test_static_only_until_warm(svc_env):
    mk, db, clock = svc_env
    _insert(db, [_row("a")])
    a = mk()
    await a.on_chain("SPY", _chain(), S, {}, clock.t)
    a.tick("SPY", positions=False)                                              # 首屏预热期间：静态口径先可用
    assert a.view("SPY")["status"] == "ok" and a.view("SPY", model="orderflow")["status"] == "warming"
    assert not a._frames["SPY"] and "SPY" not in a._state
    a.tick("SPY")
    assert a.view("SPY", model="orderflow")["status"] == "ok" and len(a._frames["SPY"]) == 1


async def test_history_gap_is_reported_not_substituted(svc_env):
    mk, db, clock = svc_env
    _insert(db, [])
    a = mk()
    await a.on_chain("SPY", _chain(), S, {}, clock.t)
    a.tick("SPY")
    clock.t += timedelta(minutes=14)                                            # 10 分钟前那一刻没有快照
    a.tick("SPY")
    assert a.view("SPY")["history"]["10m"] is None


async def test_after_close_rolled_oi_not_added_twice(svc_env):
    mk, _, clock = svc_env
    clock.t = datetime(2026, 12, 12, 12, 0, tzinfo=ET)
    st = ps.DayPositions("SPY", date(2026, 12, 11))
    ks = [650.0 + i for i in range(30)]
    _feed(st, *[_row(f"k{i}", day=date(2026, 12, 11), k=k) for i, k in enumerate(ks)])
    a = mk()
    same = a.compute_frame("SPY", _chain(ks), S, clock.t, st)
    assert same["calibration"]["traded_contracts"] == 30
    rolled = a.compute_frame("SPY", _chain(ks, oi=1080), S, clock.t, st)
    assert rolled["calibration"]["traded_contracts"] == 0 and rolled["calibration"]["init"] == "eod"


async def test_api_contract(settings):
    s = settings.model_copy(update={"TICKERS": ["SPY"]})
    app = create_app(s, start_sources=False, replay_flow=False, analytics_loop=False, scanner_loop=False, replay_closed=False)
    async with app.router.lifespan_context(app):
        ex = app.state.exposures
        now = datetime(2026, 12, 10, 11, 0, tzinfo=ET)
        ex.now_fn = lambda: now
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            q = {"ticker": "SPY", "model": "naive"}
            assert (await c.get("/api/exposures", params=q)).json()["status"] == "pending"
            await ex.on_chain("SPY", _chain(), S, {}, now)
            import asyncio
            await asyncio.to_thread(ex.tick, "SPY")
            r = (await c.get("/api/exposures", params={**q, "metric": "chex_1d_usd"})).json()
            assert r["status"] == "ok" and set(r["totals"]) == set(METRICS) and set(r["history"]) == {"10m", "30m", "60m"}
            assert r["totals"]["chex_1d_usd"] == pytest.approx(26 * r["totals"]["chex_15m_usd"])  # 390 / 15
            assert (await c.get("/api/exposures", params={**q, "model": "bad"})).status_code == 400
            assert "model" not in (await c.get("/api/exposures", params={"ticker": "SPY"})).json()   # 默认口径不变
            assert "SPY" in (await c.get("/api/health")).json()["exposures"]
    assert YEAR_MIN == 102060


async def test_closed_market_rebuilds_last_session_from_tape(svc_env):
    """周末启动、没有当日快照：用逐笔重建收盘 + 前 10/30/60 分钟，含已到期的 0DTE。"""
    mk, db, clock = svc_env
    day = date(2026, 12, 11)
    rows = [_row(f"a{h}{i}", day=day, hh=h, exp=e, k=k, n=50 * (i + 1), sv=1000 * h)
            for h in (15, 18) for i, (e, k) in enumerate([(day, 700.0), (day, 705.0), (EXP, 700.0)])]
    rows += [_row("late", day=day, hh=20, exp=day, k=700.0, n=3000, sv=30000) | {"occurred_at": f"{day}T20:40:00Z"}]  # 15:40 ET
    _insert(db, rows)
    clock.t = datetime(2026, 12, 12, 12, 0, tzinfo=ET)
    a = mk()
    cleared = _chain()
    cleared.bid[:] = 0  # 周末链买价被清空（SPX 实况）：现链算不出，重建仍可用
    await a.on_chain("SPY", cleared, S, {}, clock.t)
    a.tick("SPY")
    assert a.latest_frame("SPY")["chain_at"] is None
    for scope in ("all", "0dte"):
        for metric in ("gex_usd_1pct", "dex_usd", "vex_usd", "chex_15m_usd", "spex_usd"):
            v = a.view("SPY", model="orderflow", scope=scope, metric=metric)
            assert v["status"] == "ok" and any(v["by_strike"]["values"]), (scope, metric)
    v = a.view("SPY", model="orderflow", scope="0dte")
    assert v["replay"]["day"] == "2026-12-11" and v["rebuilt"] and v["as_of"][11:16] == "16:00" and v["frames"] == 4
    assert [v["history"][h]["as_of"][11:16] for h in ("10m", "30m", "60m")] == ["15:50", "15:30", "15:00"]
    i = v["by_strike"]["strike"].index(700)
    n30, n60 = v["history"]["30m"]["total"], v["history"]["60m"]["total"]
    assert n30 != pytest.approx(n60) and i >= 0                         # 15:40 的大单只在之后的帧里
    b = mk()                                                            # 再次启动：直接读盘，不重算
    b._load_frames("SPY")
    b._rebuild = lambda *x: pytest.fail("不应重建")
    await b.on_chain("SPY", cleared, S, {}, clock.t)
    b.tick("SPY")
    assert b.view("SPY", scope="0dte")["status"] == "ok"
    clock.t = datetime(2026, 12, 14, 8, 0, tzinfo=ET)                   # 下周一盘前：让位给当日新链
    await b.on_chain("SPY", _chain(), S, {}, clock.t)
    b.tick("SPY")
    assert b.view("SPY")["as_of"][:10] == "2026-12-14"


def test_close_reverses_full_signed_quantity(monkeypatch):
    st = ps.DayPositions('SPY', D1, base={(EXP, True, 700.): (0., 1000.)})
    monkeypatch.setattr(ps, 'open_probability', lambda *a: (1., 1.))
    _feed(st, _row('buy'))
    assert ps.dealer_positions(_chain(), st, today=D1)['orderflow'][2] == -100
    monkeypatch.setattr(ps, 'open_probability', lambda *a: (0., -1.))
    _feed(st, _row('close', px=1.0, sv=200))
    assert ps.dealer_positions(_chain(), st, today=D1)['orderflow'][2] == 0
    assert st.by_key()[(EXP, True, 700.)][1] == 0


@pytest.mark.parametrize('year', [98280, 102060])
def test_parameterized_charm_base_and_step(year):
    v = compute_chain_exposures(S, [700.], [0.], R, Q, [.2], [True], [1.], mins_per_year=year, charm_dt_mins=10.)
    expected = -100 * greeks(S, 700., 1/year, .2, True, R, Q)['charm']
    assert v['chex_15m_shares'][0] == pytest.approx(expected * 10/year)
    assert v['chex_1d_shares'][0] == pytest.approx(expected/252)
