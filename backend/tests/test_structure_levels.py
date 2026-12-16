"""规格 1.2：结构点位引擎 + 服务 + 接口。合成数据、临时目录，0 units。"""
from __future__ import annotations

import json
import math
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import httpx
import numpy as np
import pytest

from app.engine import exposures as ex
from app.engine import structure_levels as sl
from app.engine.exposures import Chain, preprocess, q_hat, taus
from app.main import create_app
from app.services.structure_service import StructureService
from app.timeutil import ET, wall

S, R, Q = 700.0, 0.04, 0.012
D = date(2026, 12, 10)                       # 周四
NOW = datetime(2026, 12, 10, 11, 0, tzinfo=ET)
EXPS = (D, date(2026, 12, 11), date(2026, 12, 18))


def _chain(spot=S, exps=EXPS, step=0.01, oi=None, iv=0.18):
    ks = [round(spot * (1 + i * step), 2) for i in range(-12, 13)]
    rows = [(k, c, e) for e in exps for k in ks for c in (True, False)]
    n = len(rows)
    K, call, exp = np.array([x[0] for x in rows]), np.array([x[1] for x in rows]), [x[2] for x in rows]
    if oi is None:   # Call 集中在上方、Put 集中在下方
        oi = np.where(call, 4000 * np.exp(-((K / spot - 1.03) / 0.02) ** 2), 5000 * np.exp(-((K / spot - 0.97) / 0.02) ** 2)) + 10
    mid = np.maximum(0.05, np.where(call, spot - K, K - spot)) + 3.0
    return Chain(K, call, exp, np.full(n, iv), np.asarray(oi, dtype=float), np.ones(n), mid - .05, mid + .05)


def _st(ch=None, **kw):
    ch = ch or _chain()
    clean, _ = preprocess(ch, S)
    return sl.compute_structure(clean, q_hat(clean, "naive"), S, NOW, raw=ch, r=R, q=Q, **kw)


# ---------------- Zero Gamma / VT ----------------
def _spec_reference(K, tau, iv, Qd, kappa):
    """规格附录 Python 的直译（独立实现），用来核对根处函数值与网格值。"""
    def f(x, couple):
        s = np.clip(iv - (kappa * np.log(x / S) if couple else 0.0), 0.05, 2.5)
        t = np.maximum(tau, 1 / 102060)
        d1 = (np.log(x / K) + (R - Q + .5 * s ** 2) * t) / (s * np.sqrt(t))
        d2 = d1 - s * np.sqrt(t)
        p = np.exp(-Q * t) * np.exp(-.5 * d1 ** 2) / np.sqrt(2 * np.pi)
        g = p / (x * s * np.sqrt(t))
        if not couple:
            return np.sum(Qd * 100 * g * x ** 2 * .01)
        return np.sum(Qd * 100 * x * (g * .01 * x - p * d2 / s * (-.01 * kappa)))
    return f


def test_flip_and_vol_trigger_match_spec_reference():
    clean, _ = preprocess(_chain(), S)
    Qd, tau = q_hat(clean, "naive"), taus(clean, NOW)
    zg, vt = sl.extract_gamma_flip_and_vol_trigger(S, clean.strike, tau, R, Q, clean.iv, clean.is_call, Qd, 1.2)
    f = _spec_reference(clean.strike, tau, clean.iv, Qd, 1.2)
    for res, couple in ((zg, False), (vt, True)):
        assert res["status"] == "ok" and 0.85 * S <= res["value"] <= 1.15 * S
        x = res["value"]
        assert f(x - 2e-4, couple) < 0 < f(x + 2e-4, couple)       # 精度 1e-4，且斜率为正
        grid = np.linspace(.85 * S, 1.15 * S, 121)
        got = sl._grid_dampening(grid, S, clean.strike, tau, R, Q, clean.iv, Qd, 1.2 if couple else None)
        assert got == pytest.approx([f(g, couple) for g in grid], rel=1e-9, abs=1e-3)
    same = sl.extract_gamma_flip_and_vol_trigger(S, clean.strike, tau, R, Q, clean.iv, clean.is_call, Qd, 0.0)
    assert same[1]["value"] == pytest.approx(same[0]["value"], abs=2e-4)   # κ=0 → VT 退化为 Zero Gamma
    assert vt["value"] != pytest.approx(zg["value"], abs=0.01)


def test_multiple_roots_prefer_positive_slope():
    """净 Γ 沿价格 负→正→负：负斜率根离现价更近，也必须取正斜率根。"""
    K = np.array([640.0, 690.0, 730.0])
    Qd, tau = np.array([-3000.0, 2500.0, -6000.0]), np.full(3, 0.01)
    zg, _ = sl.extract_gamma_flip_and_vol_trigger(S, K, tau, 0, 0, np.full(3, .15), True, Qd)
    assert len(zg["roots"]) == 2
    up, down = sorted(zg["roots"])
    assert abs(down - S) < abs(up - S) and zg["value"] == pytest.approx(up)
    neg, _ = sl.extract_gamma_flip_and_vol_trigger(S, K, tau, 0, 0, np.full(3, .15), True, -np.array([0, 2500.0, -6000.0]) * -1)
    assert neg["value"] is None and neg["status"] == "no_positive_slope_root" and len(neg["roots"]) == 1


def test_roots_safe_on_bad_input():
    args = ([700.0], [0.01], 0.0, 0.0)
    for spot, k, t, iv, qd in ((float("nan"), *args[:2], [.2], [1.0]), (0, *args[:2], [.2], [1.0]),
                               (S, [float("nan")], [.01], [.2], [1.0]), (S, [700.0], [.01], [0.0], [1.0]),
                               (S, [700.0], [.01], [.2], [float("nan")]), (S, [], [], [], []),
                               (S, [700.0], [.01], [.2], [5.0])):
        for x in sl.extract_gamma_flip_and_vol_trigger(spot, k, t, 0, 0, iv, np.ones(len(k), bool), qd):
            assert x["value"] is None and x["status"] != "ok"
    # 1 分钟到期：远处 Γ 下溢成 0，不能被当成零根
    zg, _ = sl.extract_gamma_flip_and_vol_trigger(S, [700.0], [0.0], 0, 0, [.1], [True], [5.0])
    assert zg["value"] is None and zg["roots"] == []
    assert sl.extract_gamma_flip_and_vol_trigger(S, [690.0, 710.0], [.01] * 2, 0, 0, [.2] * 2, True, [-5.0, 5.0],
                                                 float("nan"))[1]["status"] == "invalid_kappa"


def test_vflip_and_vt_discrete():
    ks = np.array([680.0, 690, 695, 700, 705, 710])
    g = np.array([-5e6, -2e6, 1e6, -4e6, 3e6, 9e6])
    assert ex.vflip(ks, g) == 700.0                          # 前缀和 -5,-7,-6,-10,-7,2
    assert sl.vt_discrete(ks, g, 702) == {"value": 680.0, "status": "ok", "threshold_usd": -1e6}
    r = sl.vt_discrete(ks, g / 1e4, 702)
    assert r["value"] == 680.0 and r["status"] == "below_threshold"
    assert sl.vt_discrete(ks, np.abs(g), 702)["value"] is None


# ---------------- κ ----------------
def _iv_samples(days, k=1.7, n=40, seed=3):
    rng, out = np.random.default_rng(seed), []
    for d in range(days):
        px, iv = 700.0, 0.2 + d * 0.03                       # 跨夜大跳：不能进回归
        for i in range(n):
            out.append([f"d{d:02d}", i, "e", px, iv])
            r = rng.normal(0, 1e-3)
            px, iv = px * (1 + r), iv - k * r
    return out


def test_kappa_regression_and_fallback():
    r = sl.kappa_regression(_iv_samples(20))
    assert r["source"] == "regression_20d" and r["value"] == pytest.approx(1.7, rel=1e-6)
    r = sl.kappa_regression(_iv_samples(5), default=1.1)
    assert (r["value"], r["source"], r["reason"], r["days"]) == (1.1, "default", "insufficient_history", 5)
    r = sl.kappa_regression(_iv_samples(20, k=-1.0))
    assert r["value"] == 1.2 and r["reason"] == "non_positive"
    assert sl.kappa_regression([])["source"] == "default"


# ---------------- 墙体 / 0DTE / GEX Levels / Max Pain ----------------
def test_walls_zero_dte_and_levels():
    ch = _chain()
    exp = np.array(ch.expiry, dtype=object)
    ch.oi[(exp == D) & ch.is_call & (ch.strike == 707.0)] = 9e4     # 0DTE 墙与主墙分开
    ch.oi[(exp == D) & ~ch.is_call & (ch.strike == 693.0)] = 9e4
    ch.oi[(exp == EXPS[2]) & ch.is_call & (ch.strike == 714.0)] = 5e6
    st = _st(ch)
    assert st["call_wall"] == 714.0 and st["abs_gamma"] == 714.0
    assert (st["call_wall_0dte"], st["put_wall_0dte"], st["zero_dte_status"]) == (707.0, 693.0, "ok")
    gl = st["gex_levels"]["levels"]
    em = st["em_1d"]["value"]
    assert em > 0 and st["em_1d"]["expiry"] == "2026-12-11"          # 不用当日到期的跨式
    assert 0 < len(gl) <= 10 and all(abs(x["strike"] - S) <= em for x in gl)
    assert [x["score"] for x in gl] == sorted((x["score"] for x in gl), reverse=True)
    no0 = _st(_chain(exps=EXPS[2:]))
    assert no0["zero_dte_status"] == "no_0dte" and no0["call_wall_0dte"] is None and no0["put_wall_0dte"] is None
    assert no0["em_1d"]["value"] < no0["em_1d"]["straddle"]           # 多日跨式折回 1 日


def _brute(rows):
    ks = sorted({k for k, _, _ in rows})
    return min(ks, key=lambda p: sum(oi * max(0, (p - k) if c else (k - p)) for k, c, oi in rows))


def test_max_pain_isolated_by_expiry():
    a = [(690, True, 10), (690, False, 800), (700, True, 500), (700, False, 20), (710, True, 5), (710, False, 900)]
    b = [(690, True, 9000), (690, False, 1), (700, True, 10), (700, False, 10), (710, True, 1), (710, False, 1)]
    rows = [(*x, EXPS[1]) for x in a] + [(*x, EXPS[2]) for x in b]
    n = len(rows)
    ch = Chain(np.array([float(x[0]) for x in rows]), np.array([x[1] for x in rows]), [x[3] for x in rows], np.full(n, .2),
               np.array([float(x[2]) for x in rows]), np.zeros(n), np.zeros(n), np.zeros(n))
    mp = sl.max_pain_by_expiry(ch, D)
    assert [r["value"] for r in mp["by_expiry"]] == [_brute(a), _brute(b)] == [710.0, 690.0]
    assert mp["nearest"]["expiry"] == "2026-12-11" and mp["main"]["expiry"] == "2026-12-18"
    ch.oi[:6] = [0, 0, 0, np.nan, 0, 0]
    mp = sl.max_pain_by_expiry(ch, D)
    assert mp["by_expiry"][0]["value"] is None and mp["nearest"]["value"] == 690.0   # 没有 OI 不给值
    ch.oi[:] = 0
    assert sl.max_pain_by_expiry(ch, D)["status"] == "insufficient_sample"


def test_structure_empty_chain():
    ch = _chain()
    ch.iv[:] = 0
    st = _st(ch)
    assert st["status"] == "insufficient_sample" and st["max_pain"]["status"] == "ok"
    assert sl.level_set(st) == {} and sl.level_set(None) == {}


# ---------------- Blind Spots ----------------
def _rets(days=20, seed=0):
    rng = np.random.default_rng(seed)
    t0 = wall(datetime(2026, 11, 2, 9, 30, tzinfo=ET))
    return {t0 + d * 86400 + (i + 2) * 300: float(rng.normal(0, 1e-3)) for d in range(days) for i in range(77)}


def test_beta_rho_momz():
    rb = _rets()
    noise = _rets(seed=9)
    ra = {t: 0.8 * v + 0.2 * noise[t] for t, v in rb.items()}
    br = sl.beta_rho(ra, rb)
    x, y = np.array(list(rb.values())), np.array(list(ra.values()))
    assert br["beta"] == pytest.approx(np.cov(y, x, bias=True)[0, 1] / x.var()) and br["days"] == 20
    assert br["rho"] == pytest.approx(np.corrcoef(x, y)[0, 1])
    assert sl.mom_z(rb) == pytest.approx(x[-78:].sum() / (x.std() * math.sqrt(78)))
    assert sl.beta_rho(ra, {t: v for t, v in list(rb.items())[:100]})["status"] == "insufficient_sample"
    assert sl.beta_rho(ra, dict.fromkeys(rb, 0.0))["status"] == "zero_variance" and sl.mom_z({}) is None


def test_log_returns_skip_overnight_and_gaps():
    a = wall(datetime(2026, 12, 9, 15, 55, tzinfo=ET))
    b = wall(datetime(2026, 12, 10, 9, 35, tzinfo=ET))
    r = sl.log_returns({a: 100.0, a + 300: 101.0, b: 110.0, b + 300: 111.0, b + 900: 120.0})
    assert sorted(r) == [a + 300, b + 300] and r[a + 300] == pytest.approx(math.log(1.01))


def test_blind_spots_filter_rank_and_density():
    mk = lambda a, rho, beta, lv, mz=0.0, sb=100.0: {  # noqa: E731
        "asset": a, "spot": sb, "beta": beta, "rho": rho, "mom_z": mz, "levels": lv}
    assets = [mk("A", .9, 1.0, {"CW": 102.0, "PW": 97.0}), mk("B", -.8, .5, {"CW": 104.0}, -2.0),
              mk("WEAK", .49, 1.0, {"CW": 95.0}), mk("BAD", float("nan"), 1.0, {"CW": 95.0}), mk("EDGE", .5, 1.0, {"ABS": 106.0})]
    bs = sl.blind_spots(S, assets)
    use = {a["asset"]: a for a in bs["assets"]}
    assert use["WEAK"]["reason"] == "weak_correlation" and use["BAD"]["reason"] == "invalid_input" and use["EDGE"]["used"]
    lv = bs["levels"]
    assert [x["label"] for x in lv] == ["BL 1", "BL 2", "BL 3"]
    assert lv[0]["price"] == pytest.approx(S * 1.02, abs=.1)                       # A.CW 与 B.CW（β=.5）重叠
    assert lv[0]["density"] == pytest.approx(.81 + .64 * 2, rel=1e-3)              # ρ²(1+.5|MomZ|)
    assert {(s["asset"], s["level"]) for s in lv[0]["sources"]} == {("A", "CW"), ("B", "CW")}
    assert [x["density"] for x in lv] == sorted((x["density"] for x in lv), reverse=True)
    w = sl.blind_spots(S, assets, weights={"PW": 10.0})["levels"][0]
    assert w["price"] == pytest.approx(S * .97, abs=.1)                             # ω 可配置


def test_blind_spots_top10_and_spacing():
    lv = {f"L{i}": 100 * (1 + 0.004 * i) for i in range(-20, 21)}
    bs = sl.blind_spots(S, [{"asset": "A", "spot": 100.0, "beta": 1.0, "rho": 1.0, "mom_z": i, "levels": {k: v}}
                            for i, (k, v) in enumerate(lv.items())])
    px = sorted(x["price"] for x in bs["levels"])
    assert len(px) == 10 and min(np.diff(px)) > 2 * bs["bandwidth"] and .92 * S <= px[0] <= px[-1] <= 1.08 * S
    for bad in (float("nan"), 0, None):
        assert sl.blind_spots(bad, [])["levels"] == []


def test_rolling_basis():
    b = sl.RollingBasis()
    assert b.value(100) is None
    for t, f in ((0, 9999), (50, 7010), (80, 7012), (100, 7050)):
        b.add(t, f, 7000)
    b.add(100, float("nan"), 7000)
    assert b.value(110) == 12.0                                                    # 60 s 前的异常样本已出窗
    assert sl.project_to_futures(7000, 12.0) == 7012.0
    assert sl.project_to_futures(700, 12.0, index_per_unit=10.02) == pytest.approx(7026.0)
    assert sl.project_to_futures(None, 12.0) is None and sl.project_to_futures(7000, None) is None
    assert b.value(1000) is None


# ---------------- 服务 ----------------
class _Expo:
    def __init__(self):
        self.f = {}

    def put(self, t, at, spot=S, live=True, flow=True, **kw):
        ch = _chain(spot)
        clean, _ = preprocess(ch, spot)
        Qn = q_hat(clean, "naive")
        self.f[t] = {"ts": at.timestamp(), "day": at.date().isoformat(), "spot": spot, "r": R, "q": Q, "live": live,
                     "calibration": {} if flow else None,
                     "inputs": {"clean": clean, "raw": ch, "Q": {"naive": Qn, "orderflow": -Qn if flow else None}}, **kw}

    def latest_frame(self, t):
        return self.f.get(t)


class _Bars:
    def days(self, t):
        return []

    def bars(self, t, d):
        return []


def _closes(seed, beta=1.0):
    base, own, px, out = _rets(), _rets(seed=seed), 100.0, {}
    for t, v in base.items():
        if t % 86400 == 9 * 3600 + 40 * 60:
            out[t - 300] = px
        px *= math.exp(beta * v + 0.2 * own[t])
        out[t] = px
    return out


def _rows(spot):
    ch = _chain(spot)
    return [{"option_type": "CALL" if c else "PUT", "option_strike_price": k, "strike_time": e.isoformat(),
             "option_implied_volatility": 18.0, "option_open_interest": o, "volume": 1, "bid_price": b, "ask_price": a,
             "option_delta": None} for k, c, e, o, b, a in zip(ch.strike, ch.is_call, ch.expiry, ch.oi, ch.bid, ch.ask)]


def _service(settings, now, fail=()):
    def chain(t):
        if t in fail:
            raise RuntimeError("OpenD 限频")
        return 200.0, _rows(200.0)
    s = settings.model_copy(update={"TICKERS": ["SPY", "QQQ"], "STRUCTURE_POOL": "SPY,QQQ,NVDA,TLT"})
    expo = _Expo()
    rand = {"TLT": lambda: _closes(5, beta=0.0)}
    svc = StructureService(s, expo, _Bars(), now_fn=lambda: now[0], fetch_chain=chain,
                           fetch_bars5=lambda t, a, b: rand.get(t, lambda: _closes(len(t) + ord(t[0])))())
    return svc, expo


def test_service_layers_pool_and_persist(settings):
    now = [NOW.replace(hour=9, minute=20)]
    svc, expo = _service(settings, now)
    assert svc.view("SPY")["status"] == "pending" and svc.tick("SPY") is False
    for t in ("SPY", "QQQ"):
        expo.put(t, now[0], live=False)
        assert svc.tick(t)
    assert svc.tick("SPY") is False                                             # 同一帧不重算
    svc.refresh_pool()
    h = svc.health()
    assert h["pool"]["count"] == 4 and h["tickers"]["SPY"]["status"] == {"naive": "ok", "orderflow": "ok"}
    locked = svc.view("SPY")["static_anchor"]
    assert locked["late"] is False
    for i in range(3):                                                          # 开盘后：动态更新，锚点不动
        now[0] = NOW + timedelta(minutes=i)
        expo.put("SPY", now[0], spot=S * 1.01)
        svc.tick("SPY")
    expo.put("SPY", now[0] + timedelta(seconds=10))
    assert svc.tick("SPY") is False                                             # 1 分钟内不重算
    v = svc.view("SPY")
    assert v["live"] and v["static_anchor"] == locked and v["spot"] == S * 1.01
    assert len(v["walls_0dte_series"]) == 3 and v["walls_0dte_series"][0][1] == v["call_wall_0dte"]
    use = {a["asset"]: a for a in v["blind_spots"]["assets"]}
    assert "SPY" not in use and use["QQQ"]["used"] and use["NVDA"]["used"]
    assert use["TLT"]["reason"] == "weak_correlation" and v["blind_spots"]["levels"][0]["label"] == "BL 1"
    assert svc.view("SPY", model="orderflow")["zero_gamma"] != v["zero_gamma"]
    with pytest.raises(ValueError):
        svc.view("SPY", model="x")
    json.dumps(v, allow_nan=False)                                              # 不含 NaN，接口可直接序列化
    svc.save()
    again, _ = _service(settings, now)
    assert again._anchor["SPY"] == locked and len(again._walls0["SPY"]["pts"]) == 3


def test_service_missing_assets_and_warming(settings):
    now = [NOW]
    svc, expo = _service(settings, now, fail=("NVDA",))
    expo.put("SPY", now[0], flow=False)
    svc.tick("SPY")
    svc.refresh_pool()
    h = svc.health()["pool"]
    assert "NVDA" in h["missing"] and h["count"] == 3
    v = svc.view("SPY")
    assert v["status"] == "ok" and v["static_anchor"]["late"] is True
    assert svc.view("SPY", model="orderflow")["status"] == "warming"
    a = {x["asset"]: x for x in v["blind_spots"]["assets"]}
    assert a["NVDA"]["reason"] == "no_data" and a["QQQ"]["used"] is False       # QQQ 还没有点位
    now[0] = NOW + timedelta(days=2)                                            # 周六：标成最近交易日回放
    v = svc.view("SPY")
    assert v["live"] is False and v["replay"]["day"] == "2026-12-10"


async def test_iv_samples_only_in_session(settings):
    svc, _ = _service(settings, [NOW])
    await svc.on_chain("SPY", _chain(), S, {}, NOW)
    await svc.on_chain("SPY", _chain(), S, {}, NOW.replace(hour=18))
    assert len(svc._iv["SPY"]) == 1 and svc._iv["SPY"][0][4] == pytest.approx(.18)
    assert svc.kappa("SPY")["source"] == "default"


async def test_api_route(settings):
    app = create_app(settings, start_sources=False, analytics_loop=False, scanner_loop=False, replay_closed=False)
    async with app.router.lifespan_context(app):
        expo = _Expo()
        expo.put("SPY", NOW)
        app.state.structure.expo = expo
        app.state.structure.tick("SPY")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            v = (await c.get("/api/structure-levels", params={"ticker": "spy"})).json()
            for k in ("zero_gamma", "vflip", "volatility_trigger", "vt_discrete", "call_wall", "put_wall", "abs_gamma",
                      "call_wall_0dte", "put_wall_0dte", "gex_levels", "max_pain", "blind_spots"):
                assert k in v
            assert v["status"] == "ok" and v["futures_basis"]["status"] == "no_source"
            assert (await c.get("/api/structure-levels", params={"ticker": "SPX"})).json()["status"] in ("pending", "no_source")
            assert (await c.get("/api/structure-levels", params={"ticker": "SPY", "model": "x"})).status_code == 400
            assert (await c.get("/api/structure-levels", params={"ticker": "ZZZ"})).status_code == 404
            h = (await c.get("/api/health")).json()
            assert h["structure"]["tickers"]["SPY"]["status"]["naive"] == "ok" and "pool" in h["structure"]
            assert h["nightwatch_units"]["used"] == 0
