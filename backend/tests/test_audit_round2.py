"""第二轮审计（docs/audit_round2_3txt.md）Batch 2 回归：
P0-01 call_rich 生产接线 / P1-07 破墙与同窗价波；P1-03 同期限锁墙；P1-05/06 尾盘冻结与交叉报价回退；P1-10 双翼冷启动门控。"""
import threading
import types
from datetime import date, datetime, timedelta

import numpy as np
import pytest

from app.engine import vol_surface as vs
from app.timeutil import ET
from tests.synth import make_chain
from tests.test_micro_service import FakeExpo, FakeKlines, FakeStore, flow

NOW = datetime(2026, 12, 15, 11, 0, tzinfo=ET)
TODAY = NOW.date()


def _micro(frame=None, rows=(), now=NOW, klines=None):
    from app.services.micro_service import MicroService
    return MicroService(None, None, FakeStore(list(rows)), klines or FakeKlines(), FakeExpo(frame), now_fn=lambda: now)


def _smile(rr25, expiry=TODAY.isoformat(), dte=0):
    return lambda t: {"status": "ok", "slices": [{"expiry": expiry, "dte": dte, "status": "ok", "skew": {"rr25": rr25}}]}


def _iv_up(ts):
    return lambda t: [{"ts": ts - 600, "atm_0dte": 0.30, "source": "surface"},
                      {"ts": ts - 60, "atm_0dte": 0.33, "source": "surface"}]


BUY = [{"right": "C", "side": "at_ask", "premium_usd": 1e5}]                     # 主动买占比 100%
MIX = [{"right": "C", "side": "at_ask", "premium_usd": 3e4}, {"right": "C", "side": "at_bid", "premium_usd": 7e4}]  # 30%


# ---------------- P0-01：非 call_rich 绝不输出逼空 / 墙压制 ----------------
@pytest.mark.parametrize("smile", [None, _smile(-0.03), _smile(0.0), lambda t: {"status": "warming"}])
def test_non_call_rich_never_outputs_direction(smile):
    ts = NOW.timestamp()
    s = _micro()
    s.smile_fn, s.iv_hist_fn = smile, _iv_up(ts)
    gens = [{"ts": ts - 600, "spot": 100.0}, {"ts": ts, "spot": 103.0}]
    for rows in (BUY, MIX):
        out = s._call_split(rows, gens, "AAPL", ts)
        assert out["state"] not in ("CALL_SQUEEZE_BULL", "CALL_WALL_SUPPRESS_BEAR")
        assert out["state"] is None


def test_replay_day_without_smile_is_unavailable():
    ts = NOW.timestamp()
    s = _micro()
    s.smile_fn, s.iv_hist_fn = _smile(0.05), _iv_up(ts)
    out = s._call_split(BUY, [{"ts": ts - 600, "spot": 100.0}, {"ts": ts, "spot": 101.0}], "AAPL", ts, live=False)
    assert out["state"] is None and out["status"] == "unavailable"


def test_pulse_production_path_respects_call_rich():
    """生产路径（pulse_view → _pulse_step → _call_split），不是直接调纯函数。"""
    rows = flow(NOW - timedelta(minutes=20), 20)
    from tests.test_micro_service import FlatKlines
    s = _micro(rows=rows, klines=FlatKlines())                   # 现货来自分钟 K 线（审计 P0-02 后不再用链现货回填）
    s.smile_fn = _smile(-0.02)                                   # Put 偏贵 + Call 主动买 100% 也不能报逼空
    cs = s.pulse_view("SPY")["call_split"]
    assert cs["state"] is None and cs["status"] == "not_call_rich" and cs["inputs"]["call_active_buy_share"] == 1.0
    assert cs["call_rich"]["call_rich"] is False and cs["call_rich"]["source"] == "vol_surface_smile"


# ---------------- call_rich：按主动买占比正确分裂 ----------------
def test_call_rich_splits_by_active_buy_share():
    ts = NOW.timestamp()
    s = _micro()
    s.smile_fn, s.iv_hist_fn = _smile(0.02), _iv_up(ts)
    gens = [{"ts": ts - 600, "spot": 100.0}, {"ts": ts, "spot": 101.0}]
    hi = s._call_split(BUY, gens, "AAPL", ts)
    assert hi["state"] == "CALL_SQUEEZE_BULL" and hi["flow_squeeze"] and hi["spot_iv_up"]
    lo = s._call_split(MIX, gens, "AAPL", ts)
    assert lo["state"] == "CALL_WALL_SUPPRESS_BEAR" and not lo["flow_squeeze"]
    assert hi["call_rich"]["call_rich"] is True


def test_spot_change_uses_same_window_as_iv():
    """d_spot 只取 [ts−12m, ts]；窗口外的老价格不得进入（旧实现用 gens 首尾）。"""
    ts = NOW.timestamp()
    s = _micro()
    s.smile_fn, s.iv_hist_fn = _smile(0.02), _iv_up(ts)
    gens = [{"ts": ts - 3600, "spot": 90.0}, {"ts": ts - 600, "spot": 102.0}, {"ts": ts, "spot": 101.0}]
    out = s._call_split(BUY, gens, "AAPL", ts)
    assert out["inputs"]["d_spot"] == pytest.approx(-1.0) and out["spot_iv_up"] is False


def test_iv_change_never_crosses_expiry_or_source():
    ts = NOW.timestamp()
    s = _micro()
    expiry = "2026-12-18"
    points = [
        {"ts": ts - 600, "source": "surface", "atm_0dte": .30, "atm_ref": .20, "atm_ref_label": f"nearest:{expiry}"},
        {"ts": ts - 300, "source": "chain", "atm_0dte": .32, "atm_ref": .29, "atm_ref_label": f"nearest:{expiry}"},
        {"ts": ts - 60, "source": "surface", "atm_ref": .21, "atm_ref_label": f"nearest:{expiry}"},
        {"ts": ts, "source": "surface", "atm_ref": .40, "atm_ref_label": "30d"},
    ]
    s.iv_hist_fn = lambda t: points
    assert s._atm_iv_change("AAPL", ts - 720, ts, expiry) == pytest.approx(.01)
    assert s._atm_iv_change("AAPL", ts - 720, ts, TODAY.isoformat()) is None
    points[2]["source"] = "other"
    assert s._atm_iv_change("AAPL", ts - 720, ts, expiry) is None


def _wall_frame(spot_mult=1.0, vol_boost=False):
    chain, _ = make_chain(NOW, [TODAY], S=700.0)
    chain.oi = np.where(chain.is_call, chain.oi * 3.0, chain.oi)
    frame = {"spot": 700.0, "r": 0.04, "q": 0.012, "inputs": {"clean": chain}, "scopes": {}}
    s = _micro(frame)
    cw = s._wall_break_inputs("AAPL", TODAY.isoformat())["call_wall"]
    assert cw is not None
    frame["spot"] = cw * spot_mult
    if vol_boost:
        i = np.flatnonzero(chain.is_call & (chain.strike == cw))
        chain.volume[i] = chain.oi[i] * 2
    return s, cw


def test_wall_break_confirms_squeeze_without_iv():
    ts = NOW.timestamp()
    s, cw = _wall_frame(spot_mult=0.995)                          # spot ≥ CW × 0.992
    s.smile_fn = _smile(0.02)
    gens = [{"ts": ts - 600, "spot": 100.0}, {"ts": ts, "spot": 99.0}]      # 价跌：spot_iv_up 不成立
    out = s._call_split(BUY, gens, "AAPL", ts, flex_fn=lambda: {"flex_crowded": True})
    assert out["wall_break"] is True and out["state"] == "CALL_SQUEEZE_BULL"
    assert out["inputs"]["call_wall"] == cw and out["inputs"]["call_flex_elevated"] is True
    no_flex = s._call_split(BUY, gens, "AAPL", ts, flex_fn=lambda: {"flex_crowded": False})
    assert no_flex["wall_break"] is False and no_flex["state"] == "CALL_WALL_SUPPRESS_BEAR"


def test_volume_gt_oi_at_call_wall_feeds_flow_squeeze():
    ts = NOW.timestamp()
    s, cw = _wall_frame(spot_mult=0.995, vol_boost=True)
    s.smile_fn = _smile(0.02)
    out = s._call_split([], [{"ts": ts - 600, "spot": 99.0}, {"ts": ts, "spot": 99.0}], "AAPL", ts,
                        flex_fn=lambda: {"flex_crowded": True})
    assert out["inputs"]["volume_gt_oi_wall_flow"] is True
    assert out["flow_squeeze"] is True and out["state"] == "CALL_SQUEEZE_BULL"     # 无主动买比例，靠 Volume > OI


# ---------------- P1-03：微笑与 PW/ZG/CW 同期限 ----------------
def test_structure_expiry_levels_locked_to_expiry():
    from app.engine import hgreeks as H
    from app.engine.clock import annual_minutes, tau_years
    from app.services.structure_service import StructureService
    e0, e1 = TODAY, TODAY + timedelta(days=3)
    chain, _ = make_chain(NOW, [e0, e1], S=700.0)
    chain.oi = np.where(chain.is_call, chain.oi * 3.0, chain.oi)
    chain.oi = np.where([e == e1 for e in chain.expiry], chain.oi * 10.0, chain.oi)   # 远期 OI 主导全链
    st = types.SimpleNamespace(expo=FakeExpo({"spot": 700.0, "r": 0.04, "q": 0.012, "inputs": {"clean": chain}, "scopes": {}}),
                               now_fn=lambda: NOW)
    a, b = StructureService.expiry_levels(st, "SPY", e0.isoformat()), StructureService.expiry_levels(st, "SPY", e1.isoformat())
    assert a["expiry"] == e0.isoformat() and b["expiry"] == e1.isoformat()
    assert a["status"] == "ok" and a["scope"] == "single_expiry" and a["convention"] == "street_oi"
    only0 = H.slice_levels(H.rows_from_chain(chain, e0), 700.0, tau_years(e0, NOW, annual_minutes("SPY")), 0.04, 0.012)
    assert (a["put_wall"], a["call_wall"], a["zero_gamma"]) == (only0["put_wall"], only0["call_wall"], only0["zero_gamma"])
    assert StructureService.expiry_levels(st, "SPY", "2030-01-01")["status"] == "unavailable"


def _vol_svc(now=NOW):
    from app.services.vol_surface_service import VolSurfaceService
    v = object.__new__(VolSurfaceService)
    v.tickers, v._sess, v._seen, v._lock, v._hist = ["SPY"], {}, {}, threading.Lock(), {}
    v.now_fn = lambda: now
    v.levels_fn = None
    return v


def _view(at=NOW):
    sl = lambda e: {"expiry": e, "dte": 0, "status": "ok", "skew": {"rr25": 0.01}}   # noqa: E731
    return {"ticker": "SPY", "status": "ok", "at": at.isoformat(), "slices": [sl("2026-12-15"), sl("2026-12-18")], "skipped": []}


def test_surface_view_expiry_returns_only_same_expiry_levels():
    import time
    v = _vol_svc()
    v._cur = {"SPY": {"view": _view(), "res": None, "at": NOW, "mono": time.monotonic(), "live": True}}
    v.levels_fn = lambda t, e: {"expiry": e, "status": "ok", "put_wall": 690.0, "call_wall": 710.0, "zero_gamma": 700.0}
    out = v.surface_view("SPY", expiry="2026-12-18")
    assert [s["expiry"] for s in out["slices"]] == ["2026-12-18"]
    assert out["levels"]["expiry"] == "2026-12-18" and out["levels"]["call_wall"] == 710.0
    v.levels_fn = lambda t, e: {"expiry": "2026-12-15", "status": "ok", "call_wall": 999.0}   # 全期限 / 他期限墙体
    bad = v.surface_view("SPY", expiry="2026-12-18")
    assert bad["levels"]["call_wall"] is None and bad["levels"]["status"] == "unavailable"


# ---------------- P1-05：尾盘冻结 ----------------
@pytest.mark.parametrize(
    "ticker, day, close_hour",
    [("SPY", date(2026, 12, 15), 16), ("SPX", date(2026, 12, 15), 16), ("SPXW", date(2026, 11, 27), 13)],
)
def test_tick_freezes_in_last_five_minutes(ticker, day, close_hour):
    import time
    close = datetime(day.year, day.month, day.day, close_hour, tzinfo=ET)
    late, snapshot = close - timedelta(minutes=3), close - timedelta(minutes=6)
    v = _vol_svc(late)
    v.tickers = [ticker]
    v._sess = {ticker: 390 if ticker == "SPY" else 405}
    v.s = types.SimpleNamespace(STREAM_OPTION_QUOTES_ENABLED=False)
    v._drain_trades = lambda: None
    v._micro_tick = lambda t: None
    good = {"view": _view(snapshot), "res": None, "at": snapshot, "mono": time.monotonic(), "live": True}
    v._cur = {ticker: good}
    calls = []
    v._calibrate = lambda *a, **k: calls.append(a) or good
    v._frames = {ticker: (None, 700.0, late, "test")}
    v.tick()
    assert calls == [] and v._cur[ticker] is good
    out = v.surface_view(ticker)
    assert out["frozen"] is True and out["frozen_at"] == good["view"]["at"]
    v._frames = {ticker: (None, 700.0, close, "test")}
    v.tick()
    assert calls == [] and v._cur[ticker] is good
    early = close - timedelta(minutes=10)
    v._frames = {ticker: (None, 700.0, early, "test")}
    v.rnd = types.SimpleNamespace(update=lambda *a: None)
    v.hub = types.SimpleNamespace(publish_threadsafe=lambda *a: None)
    v._saved = {ticker: time.monotonic()}
    v.tick()
    assert len(calls) == 1                                             # 收盘前 10 分钟仍正常重算


def test_live_tilt_uses_only_trades_in_causal_window():
    import time
    v = _vol_svc()
    t, at = "SPY", NOW.timestamp()
    v._cur = {t: {"view": _view(), "res": {}, "mono": time.monotonic(), "live": True}}
    v._smooth, v._micro = {}, {}
    v._saved = {"m" + t: time.monotonic()}
    v.hub = types.SimpleNamespace(publish_threadsafe=lambda *a: None)
    v._load = lambda _: None
    v._micro_path = lambda *_: None
    v._trades = {t: [(ts, TODAY.isoformat(), {}) for ts in (at + 1, at - 30, at - 29, at)]}
    seen = []
    v.factors = lambda *args, trades: seen.extend(row[0] for row in trades) or {}
    v._micro_tick(t)
    assert seen == [at - 29, at]


# ---------------- P1-06：交叉报价回退 ----------------
def test_vendor_iv_filter_rejects_outlier_and_butterfly():
    ks = np.array([90, 95, 100, 105, 110, 115.0])
    iv = np.array([0.30, 0.28, 0.26, 0.90, 0.23, 0.22])                # 105 的供应商 IV 离群
    cand = np.array([False, False, True, True, False, False])
    acc = vs.vendor_iv_filter(ks, iv, cand, 100.0, 0.05)
    assert acc.tolist() == [False, False, True, False, False, False]
    bad = vs.vendor_iv_filter(ks, np.array([0.30, 0.28, np.nan, 0.24, 0.23, 0.22]), np.array([0, 0, 1, 0, 0, 0], bool), 100.0, 0.05)
    assert not bad.any()


def test_build_slice_crossed_quotes_fall_back_to_filtered_vendor_iv():
    exp = TODAY + timedelta(days=3)
    chain, _ = make_chain(NOW, [exp], S=700.0)
    otm_c = np.flatnonzero(chain.is_call & (chain.strike >= 720) & (chain.strike <= 760))
    for j, i in enumerate(otm_c):                                       # 盘后：一批 OTM Call bid > ask
        chain.bid[i], chain.ask[i] = chain.ask[i] + 0.5, chain.bid[i]
    bad_i = otm_c[3]
    chain.iv[bad_i] = chain.iv[bad_i] + 0.40                            # 其中一个供应商 IV 离群
    ctx = vs.Ctx(session=390, american=False, curve=[(0.0, 0.04)], dividends=[])
    sl = vs.build_slice(chain, exp, 700.0, NOW, ctx)                    # 不抛异常
    assert sl["status"] == "ok"
    fb = sl["crossed_fallback"]
    assert fb["candidates"] == len(otm_c) and fb["rejected"] >= 1 and fb["accepted"] >= 1
    assert sl["dropped"]["crossed"] == len(otm_c)
    used = {float(k) for k, s in zip(sl["strike"], sl["src"]) if s.endswith("vendor_xq")}
    assert float(chain.strike[bad_i]) not in used
    assert np.all(np.isfinite(sl["iv"])) and np.all((sl["iv"] > 0.01) & (sl["iv"] < 2.0))


# ---------------- P1-10：< 5 天冷启动门控 ----------------
@pytest.mark.parametrize("fn,mode,quad", [(lambda t, d: 4, "cold_start_1d", False), (lambda t, d: 5, "tod_ready", True),
                                          (None, "cold_start_1d", False), (lambda t, d: 1 / 0, "cold_start_1d", False)])
def test_baseline_gate(fn, mode, quad):
    s = _micro()
    s.wing_days_fn = fn
    b = s.baseline_info("AAPL", TODAY.isoformat())
    assert b["baseline_mode"] == mode and b["quad_cd_enabled"] is quad


def test_wing_tod_days_counts_only_two_wing_days_and_gates_micro_view():
    from app.services.vol_surface_service import WING_MIN_BUCKETS
    v = _vol_svc()
    both = {"front": {b: {"tilt_call": 0.1, "tilt_put": 0.2} for b in range(WING_MIN_BUCKETS)}}
    atm_only = {"front": {b: {"tilt_call": None, "tilt_put": None, "atm": 0.2} for b in range(13)}}
    for i in range(4):
        v._hist[(f"2026-12-0{i + 1}", "SPY")] = both
    for i in range(5, 9):
        v._hist[(f"2026-12-0{i + 1}", "SPY")] = atm_only                # 只有 ATM 的日子不算
    assert v.wing_tod_days("SPY", "2026-12-15") == 4
    out = v._micro_response("SPY", {"day": "2026-12-15", "points": []}, 15)
    assert out["baseline"]["baseline_mode"] == "cold_start_1d" and out["quad_cd_enabled"] is False
    v._hist[("2026-12-12", "SPY")] = both
    assert v._micro_response("SPY", {"day": "2026-12-15", "points": []}, 15)["quad_cd_enabled"] is True
