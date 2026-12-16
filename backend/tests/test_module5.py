"""Offline module 5 fixtures. All timestamps on the enriched tape are Unix ms."""
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from app.engine import baseline as bl
from app.engine import signals as sg
from app.services.analytics_service import AnalyticsService
from app.timeutil import ET

FRI = datetime(2026, 12, 11, 11, tzinfo=ET)
MON = datetime(2026, 12, 14, 8, tzinfo=ET)
DAY = FRI.date().isoformat()
Z = {"status": "ok", "z": 3.5}


def test_tod_signed_and_log_missing_samples():
    assert [bl.bucket_of(i) for i in range(390)] == [i // 5 for i in range(390)]
    assert bl.tod_z(-20, [-10] * 20, log_transform=False)["z"] < 0
    assert bl.tod_z(3, [1] * 20, log_transform=True)["median"] == pytest.approx(.69314718)
    assert bl.tod_z(1, [1] * 20 + [None], log_transform=False)["status"] == "insufficient_sample"
    assert [bl.quarantine(i) for i in (4, 5, 379, 380)] == [True, False, False, True]
    assert bl.quarantine(14, True) and not bl.quarantine(15, True)


def test_noise_requires_fourteen_distinct_sessions_per_minute():
    a = dict(time=34260, open=100, close=101)
    b = dict(a, time=34320)
    r = bl.noise_area([a, b], [[a, b]] * 13 + [[a, a]], 99)
    assert r["status"] == "insufficient_sample"
    assert [x["sod"] for x in r["curve"]] == [34260]
    assert r["series"][0]["lower"] == pytest.approx(98.01)


def test_q_gate_and_missing_factor():
    z = dict(dex=1, flowratio=-1, rr25_change=1, near_call_change=-1)
    q = bl.q_scores(dict(status="ok", value=1), list(range(100, 170)), z, list(range(-5, 5)),
                    {"option": [2.5, 5], "volatility": [2, 5]})
    assert q["option"]["value"] == 2.5 and q["gate"]["blocked"] == ["volatility"]
    assert q["momentum"]["value"] > 2.5 and q["seasonality"]["value"] < 0
    assert not bl.q_scores({}, [], {}, [], {"option": [0, 5]})["gate"]["allow"]


def test_speed_direction_and_wall_threshold():
    s = dict(spot=100, upper_noise=99, vwap=98, tide_5m_diff=1, local_spex=-2,
             spex_p85=1, call_wall_0dte=99)
    assert sg.detect_0dte_gamma_squeeze(s, Z, Z, None, 10)["signal"]
    assert not sg.detect_0dte_gamma_squeeze(s, Z, Z, None, 380)["signal"]
    assert not sg.near_positive_gamma_wall(100, "up", [100.2], [1])["warn"]
    assert sg.near_positive_gamma_wall(100, "down", [99.9, 101], [1, 20])["warning"]


def test_bottom_divergence_and_tide():
    p = [sg.Pivot(10, 600, 101, 100, 2), sg.Pivot(20, 1200, 100, 120, 3)]
    st = dict(total_net_gex=1, spot=100, vol_trigger=99, put_wall=100, vwap_z=-2,
              hiro_std_60m=100, hiro_5m=10, mean_abs_hiro_5m=1, suppress_top=True)
    assert sg.detect_hiro_wall_divergence([], p, st)["signal"]["direction"] == "up"
    p[-1].tide_otm = 1
    assert not sg.detect_hiro_wall_divergence([], p, st)["signal"]


def test_charm_pin_boundaries():
    s = dict(chex_15m_usd=1, chex_p80=1, total_net_gex=0, iv_30m_diff=0,
             spot=100, vwap=100, k_pin=100, k_pin_gex=1, pin_score=70)
    assert not sg.detect_charm_bid_and_eod_pin(s, 239)["signal"]
    assert not sg.detect_charm_bid_and_eod_pin(dict(s, chex_15m_usd=-1, chex_p80=-2), 240)["signal"]
    for m, n in [(240, 1), (300, 2), (360, 2), (361, 1), (380, 1), (381, 0)]:
        assert len(sg.detect_charm_bid_and_eod_pin(s, m)["signals"]) == n


def test_vanna_pts():
    s = dict(iv_15m_diff_pts=-2., vex_1vol_usd=-15, avg_5m_stock_dollar_vol=200, spot=101, vwap=100)
    assert sg.detect_vanna_crush(s)["signal"]["est_dealer_buyback_usd"] == 30
    assert not sg.detect_vanna_crush(dict(s, iv_15m_diff_pts=-.02))["signal"]


def fill(i=0, **kw):
    base = dict(id=i, ts_ms=int(FRI.timestamp()*1000) - 1000 + i, symbol="A", d_full=1,
                d_strict=1, is_call=True, is_multileg=False, is_exempt=False, exchange=str(i),
                size=100, premium=40000, delta=.15, dte=5, oi_t1=100, prior_vol=0, richness=.01)
    return {**base, "lambda": .85, **kw}


def test_parent_window_dedup_and_weight():
    rows = [fill(0), fill(0), fill(25), fill(50), fill(51)]
    assert not sg.cluster_sweeps(rows, rows[0]["ts_ms"] + 49)
    c, = sg.cluster_sweeps(rows[::-1], rows[0]["ts_ms"] + 110)
    assert c["total_size"] == 300 and c["exch_count"] == 3
    assert sg.detect_whale_opening_sweep(c, Z, 5)["signal"]
    assert not sg.cluster_sweeps(rows + [fill(18, is_multileg=True)], rows[0]["ts_ms"] + 110)


@pytest.mark.parametrize("change", [
    {"is_multileg": True}, {"is_exempt": True}, {"exch_count": 2}, {"weighted_lambda": .849},
    {"d_strict": 0}, {"delta": .451}, {"dte": 61}, {"total_size": 120},
    {"prior_vol": 150}, {"premium": 99999}, {"richness": 0},
])
def test_whale_filters(change):
    c, = sg.cluster_sweeps([fill(i) for i in range(3)], int(FRI.timestamp()*1000))
    assert not sg.detect_whale_opening_sweep({**c, **change}, Z, 5)["signal"]
    assert not sg.detect_whale_opening_sweep(c, dict(Z, z=3.49), 5)["signal"]


def service(root, now):
    s = SimpleNamespace(data_root=root, TICKERS=["SPY"], QUARANTINE_CONSERVATIVE=False,
                        event_dates=lambda: [], moomoo_code=lambda t: None)
    hub = SimpleNamespace(latest=lambda key: None)
    return AnalyticsService(s, hub, None, None, None, None, now_fn=lambda: now)


def put_snapshot(root, now, **data):
    path = root / "module5" / now.date().isoformat() / "SPY.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf8")


def minute():
    hist = {17: [1000] * 20}
    return dict(day=DAY, half_day=False, scores={"gate": {"allow": True}},
                flow_hist=dict(sweep_prem_call=hist, sweep_prem_put=hist), today_bars=[],
                noise={}, vwap={}, vol_today={}, vol_hist={})


def test_occ_across_weekend_restart_and_multiple_parents(tmp_path):
    a = service(tmp_path, FRI)
    a.minute["SPY"] = minute()
    rows = [fill(i, condition="S", size=size, premium=100000, prior_vol=prior,
                 symbol=symbol, is_call=symbol == "A")
            for i, size, prior, symbol in [(0, 200, 0, "A"), (100, 400, 200, "A"), (200, 200, 0, "B")]]
    put_snapshot(tmp_path, FRI, sweep_fills=rows)
    result = a._signal_work("SPY")
    assert len(result["new_events"]) == 3
    assert not a._signal_work("SPY")["new_events"]
    b = service(tmp_path, MON)
    assert not b._check_occ("SPY", MON.date(), {"trade_day": "2026-12-10", "oi_by_contract": {"A": 1000}})
    put_snapshot(tmp_path, MON, occ={"trade_day": DAY, "oi_by_contract": {"A": 460, "B": 219}})
    check = b._signal_work("SPY")
    assert len(check["new_events"]) == 3
    first, second, third = check["oi_checks"]
    assert first["sum_q_sweep"] == second["sum_q_sweep"] == 600
    assert first["oi_status"] == second["oi_status"] == "OI-CONFIRMED POSITION"
    assert third["oi_status"] == "INTRADAY TURNOVER NOISE"
    assert not service(tmp_path, MON)._signal_work("SPY").get("new_events")
    assert sg.confirm_overnight_oi([first], {}) == {}


def test_cooldown_uses_market_clock(tmp_path, monkeypatch):
    a = service(tmp_path, FRI)
    a.minute["SPY"] = minute()
    monkeypatch.setattr(sg, "detect_0dte_gamma_squeeze", lambda *args, **kw: dict(
        status="ok", signal={"signal": "BULLISH_0DTE_GAMMA_SQUEEZE", "direction": "up"}))
    for minutes, expected in [(0, 1), (29, 0), (30, 1)]:
        a.now_fn = lambda: FRI + timedelta(minutes=minutes)
        assert len(a._signal_work("SPY")["new_events"]) == expected


def test_vanna_service_conversion_and_stale_reference(tmp_path):
    a = service(tmp_path, FRI)
    a.minute["SPY"] = dict(minute(), vwap={"vwap": 100}, avg_5m_dollar_vol=200)
    a._spot = lambda t: 101
    a._levels = lambda t: {"status": "ok", "totals": {"vex_usd": -15}}
    a._iv_hist["SPY"] = [dict(ts=FRI.timestamp() - dt, atm_ref=iv, atm_ref_label="30d", atm_0dte=None)
                         for dt, iv in [(900, .20), (0, .18)]]
    result = a._signal_work("SPY")
    assert result["detectors"]["5.4_vanna_crush"]["signal"]["iv_crush_pts"] == -2
    a._iv_hist["SPY"][0]["ts"] -= 900
    assert not a._signal_work("SPY")["detectors"]["5.4_vanna_crush"]["signal"]


def test_sweep_wait_for_parent_and_avoid_double_count(tmp_path):
    a = service(tmp_path, FRI)
    a.minute["SPY"] = minute()
    f = fill(0, ts_ms=int(FRI.timestamp()*1000)-10, condition="S", size=200, premium=100000)
    put_snapshot(tmp_path, FRI, sweep_fills=[f])
    assert not a._signal_work("SPY")["new_events"]
    a.now_fn = lambda: FRI + timedelta(milliseconds=50)
    assert len(a._signal_work("SPY")["new_events"]) == 1
    assert not a._signal_work("SPY")["new_events"]


def test_occ_does_not_confirm_individual_parent():
    rows = [dict(contract="A", cluster_id=i, oi_t1=100, size=q) for i, q in enumerate([200, 400])]
    r = sg.confirm_overnight_oi(rows + rows, {"A": 459})
    assert r["A"]["sum_q_sweep"] == 600
    assert r["A"]["oi_status"] == "INTRADAY TURNOVER NOISE"


def test_baseline_calendar_and_missing_bucket(tmp_path):
    from app.services.analytics_service import _baseline_sessions
    sessions = _baseline_sessions(DAY)
    assert len(sessions) == 20 and sessions[-1] == "2026-12-10"
    assert "2026-11-26" not in sessions and "2026-11-27" not in sessions
    a = service(tmp_path, FRI)
    rows = [dict(day=d, bucket=1, value=1) for d in ("2026-10-01", *sessions[1:])]
    a.store = SimpleNamespace(query=lambda sql, params: rows)
    hist = a._flow_hist("SPY", "hiro_5m", DAY)
    assert bl.tod_z(2, hist[1], log_transform=False)["status"] == "insufficient_sample"


def test_missing_and_revised_occ(tmp_path):
    a = service(tmp_path, MON)
    path, _ = a._ledger("SPY", DAY)
    a._save_ledger(path, {"one": dict(contract="A", cluster_id="one", oi_t1=100,
                                      size=200, oi_status="PENDING")})
    occ = dict(trade_day=DAY, oi_by_contract={"B": 999})
    assert not a._check_occ("SPY", MON.date(), occ)
    assert a._oi_checks["SPY"][1][0]["oi_status"] == "PENDING"
    occ["oi_by_contract"]["A"] = 219
    assert a._check_occ("SPY", MON.date(), occ)[0]["oi_status"] == "INTRADAY TURNOVER NOISE"
    occ["oi_by_contract"]["A"] = 220
    assert a._check_occ("SPY", MON.date(), occ)[0]["oi_status"] == "OI-CONFIRMED POSITION"
    assert not a._check_occ("SPY", MON.date(), occ)


def test_bad_z_and_gate_are_not_actionable():
    c, = sg.cluster_sweeps([fill(i) for i in range(3)], int(FRI.timestamp()*1000))
    for z in (None, float("inf"), float("nan")):
        assert sg.detect_whale_opening_sweep(c, dict(Z, z=z), 5)["status"] == "unavailable"
    assert not bl.q_scores({}, [], {}, [], {"invalid": [0, 5]})["gate"]["allow"]


def _mini_service(store=None):
    s = SimpleNamespace(TICKERS=["SPX"], data_root=None)
    svc = AnalyticsService.__new__(AnalyticsService)
    svc.s, svc.store, svc.events, svc.triggers, svc._trig_day, svc.errors = s, store, {}, {}, {}, {}
    return svc


def test_triggered_history_hold_and_dedupe():
    svc = _mini_service()
    t0 = datetime(2026, 12, 11, 10, 15, 7, tzinfo=ET)
    sig = {"signal": "BULLISH_0DTE_GAMMA_SQUEEZE", "direction": "up", "entry_ref": 7000.5, "z_hiro_0dte": 2.9}
    det = {"5.1_gamma_squeeze": {"status": "ok", "signal": sig}}
    ev = svc._record("SPX", t0, det)
    assert len(ev) == 1
    svc._record("SPX", t0 + timedelta(seconds=1), det)           # 同分钟重复评估不重复入账
    h = svc.triggers["SPX"]
    assert len(h) == 1 and h[0]["module"] == "5.1" and h[0]["key_value"] == 2.9 and h[0]["time_et"] == "10:15:07"
    assert h[0]["price"] == 7000.5 and h[0]["direction"] == "up"
    # 下一秒信号消失：held 保持；超过保持时间后消失
    gone = {"5.1_gamma_squeeze": {"status": "ok", "signal": None}}
    svc._apply_hold("SPX", t0 + timedelta(seconds=5), gone)
    assert gone["5.1_gamma_squeeze"]["held"]["signal"] == "BULLISH_0DTE_GAMMA_SQUEEZE"
    late = {"5.1_gamma_squeeze": {"status": "ok", "signal": None}}
    svc._apply_hold("SPX", t0 + timedelta(seconds=200), late)
    assert "held" not in late["5.1_gamma_squeeze"]


def test_triggered_history_persists_to_sqlite_and_recovers(tmp_path):
    from app.db.sqlite_store import SqliteStore
    from app.services.analytics_service import DDL
    store = SqliteStore(tmp_path / "t.sqlite").start()
    try:
        store.submit(lambda c: [c.execute(x) for x in DDL]).result(5)
        svc = _mini_service(store)
        t0 = datetime(2026, 12, 11, 10, 15, 7, tzinfo=ET)
        svc._record("SPX", t0, {"5.2_hiro_divergence": {"status": "ok", "signal": {
            "signal": "BEARISH_CALL_WALL_DIVERGENCE", "direction": "down", "wall": 7010.0, "vwap_z": 2.4}}})
        store.submit(lambda c: None).result(5)               # 等写队列排空
        fresh = _mini_service(store)                          # 模拟重启
        fresh._load_triggers("SPX", "2026-12-11")
        got = fresh.triggers["SPX"]
        assert len(got) == 1 and got[0]["signal"] == "BEARISH_CALL_WALL_DIVERGENCE" and got[0]["key_value"] == 2.4
        assert got[0]["price"] == 7010.0 and got[0]["module"] == "5.2"
    finally:
        store.close()


def test_tod_provisional_baseline_cold_start():
    """冷启动：默认必须满 20 日（规格）；显式 min_samples 才允许临时基线，且带 provisional 标记。"""
    hist = [10.0, 12.0, 11.0, 13.0, 9.0]
    assert bl.tod_z(30.0, hist, log_transform=False)["status"] == "insufficient_sample"
    r = bl.tod_z(30.0, hist, log_transform=False, min_samples=5)
    assert r["status"] == "ok" and r["provisional"] is True and r["z"] > 5
    two = bl.tod_z(30.0, hist[:2], log_transform=False, min_samples=2)                                   # 下限 2 日
    assert two["status"] == "ok" and two["provisional"] is True and two["samples"] == 2
    assert bl.tod_z(30.0, hist[:1], log_transform=False, min_samples=2)["status"] == "insufficient_sample"
    assert bl.tod_z(30.0, hist[:2], log_transform=False, min_samples=1)["status"] == "ok"                 # 门槛不会低于 2 的地板
    assert bl.tod_z(30.0, hist[:1], log_transform=False, min_samples=1)["status"] == "insufficient_sample"
    full = bl.tod_z(30.0, hist * 4, log_transform=False, min_samples=5)
    assert full["status"] == "ok" and "provisional" not in full
    # 临时基线下 5.1 能正常产出触发，并进入当日触发历史
    s = dict(spot=100, upper_noise=99, vwap=98, tide_5m_diff=1, local_spex=-2, spex_p85=1, call_wall_0dte=99)
    z = {"status": "ok", "z": 3.5, "provisional": True}
    assert sg.detect_0dte_gamma_squeeze(s, z, z, None, 100)["signal"]["signal"] == "BULLISH_0DTE_GAMMA_SQUEEZE"


def test_default_baseline_floor_is_two_days():
    from app.config import Settings
    assert Settings.model_fields["TOD_MIN_SAMPLES"].default == 2


def test_noise_band_runs_with_two_days_and_flags_provisional():
    def bar(t, o, c): return {"time": t, "open": o, "close": c, "high": max(o, c), "low": min(o, c), "volume": 1}
    t0 = 9 * 3600 + 31 * 60
    day = lambda k: [bar(t0, 100, 100), bar(t0 + 60, 100, 100 + k)]
    today = [bar(t0, 100, 100), bar(t0 + 60, 100, 101)]
    prev = [day(1), day(3)]
    assert bl.noise_area(today, prev, 100)["status"] == "insufficient_sample"              # 规格口径：不足 14 天
    r = bl.noise_area(today, prev, 100, min_days=2)
    assert r["status"] == "ok" and r["provisional"] is True and abs(r["latest"]["sigma_bar"] - 0.02) < 1e-9
    assert bl.noise_area(today, prev[:1], 100, min_days=2)["status"] == "insufficient_sample"


def test_trigger_merge_window_keeps_one_row_and_never_drops_on_fallback():
    svc = _mini_service()
    t0 = datetime(2026, 12, 11, 10, 15, 7, tzinfo=ET)
    sig = {"signal": "BULLISH_0DTE_GAMMA_SQUEEZE", "direction": "up", "entry_ref": 7000.5, "z_hiro_0dte": 2.9}
    svc._record("SPX", t0, {"5.1_gamma_squeeze": {"status": "ok", "signal": sig}})
    # 跨分钟、仍在 120 s 合并窗口内再次命中（峰值更高）→ 合并，不新增行，峰值刷新
    svc._record("SPX", t0 + timedelta(seconds=70), {"5.1_gamma_squeeze": {"status": "ok", "signal": {**sig, "z_hiro_0dte": 4.1}}})
    h = svc.triggers["SPX"]
    assert len(h) == 1 and h[0]["hits"] == 2 and h[0]["key_value"] == 4.1 and h[0]["last_ts"] == int((t0 + timedelta(seconds=70)).timestamp())
    # 条件回落：评估返回 signal=None 不会删除 / 覆盖已触发行；10 s 内 active，之后「已回落」但仍在列表里
    svc._record("SPX", t0 + timedelta(seconds=71), {"5.1_gamma_squeeze": {"status": "ok", "signal": None}})
    v = svc._history_view("SPX", t0 + timedelta(seconds=72))
    assert len(v) == 1 and v[0]["active"] is True
    v = svc._history_view("SPX", t0 + timedelta(seconds=300))
    assert len(v) == 1 and v[0]["active"] is False and v[0]["signal"] == "BULLISH_0DTE_GAMMA_SQUEEZE"
    # 超过合并窗口再次触发 → 新增一行（时间线按倒序展示两条）
    svc._record("SPX", t0 + timedelta(seconds=400), {"5.1_gamma_squeeze": {"status": "ok", "signal": sig}})
    assert len(svc.triggers["SPX"]) == 2


def test_terminal_view_keeps_triggered_history_when_not_ok():
    svc = _mini_service()
    svc.terminal, svc.now_fn = {}, lambda: datetime(2026, 12, 11, 17, 0, tzinfo=ET)
    t0 = datetime(2026, 12, 11, 10, 15, 7, tzinfo=ET)
    svc._record("SPX", t0, {"5.1_gamma_squeeze": {"status": "ok", "signal": {"signal": "X_SIG", "direction": "up", "z_hiro_0dte": 3.0}}})
    v = svc.terminal_view("SPX", "closed")                         # 休市 / 预热中也不清空当日已触发
    assert len(v["triggered_history"]) == 1 and v["triggered_history"][0]["active"] is False


def _vanna_chain():
    import numpy as np
    from datetime import date
    from app.engine.exposures import Chain
    K = np.array([690., 695., 700., 705., 710., 690., 695., 700., 705., 710.])
    n = len(K)
    return Chain(strike=K, is_call=np.array([True] * 5 + [False] * 5), expiry=[date(2026, 12, 18)] * n,
                 iv=np.linspace(0.18, 0.22, n), oi=np.linspace(1000, 5000, n), volume=np.ones(n), bid=np.ones(n), ask=np.ones(n) * 1.1)


def test_local_vex_matches_exposure_engine_and_sign():
    """5.4：本地 BS 公式（Vanna=−φ(d1)d2/σ）合计 = module1 exposures() 的 VEX$，符号约定一致。"""
    import numpy as np
    from app.engine.exposures import exposures, preprocess, q_hat, taus
    from app.engine.vanna_local import local_vex_1vol_usd, vex_1vol_usd_from_arrays
    now = datetime(2026, 12, 15, 11, 0, tzinfo=ET)
    ch, S = _vanna_chain(), 697.0
    got = local_vex_1vol_usd(ch, S, now)
    assert got["status"] == "ok"
    c, _ = preprocess(ch, S)
    ref = exposures(c, S, q_hat(c, "naive"), taus(c, now))["total"]["vex_usd"]
    assert got["value"] == pytest.approx(ref, rel=1e-9)
    # 手算一个合约：vex = −Q̂·100·Vanna·0.01·S
    from math import log, sqrt, exp, pi
    tau, K, iv = float(taus(c, now)[0]), float(c.strike[0]), float(c.iv[0])
    d1 = (log(S / K) + 0.5 * iv * iv * tau) / (iv * sqrt(tau)); d2 = d1 - iv * sqrt(tau)
    vanna = -exp(-0.5 * d1 * d1) / sqrt(2 * pi) * d2 / iv
    one = vex_1vol_usd_from_arrays(S, [K], [tau], [iv], [2000.0], [True])
    assert one == pytest.approx(-2000.0 * 100 * vanna * 0.01 * S, rel=1e-9)
    assert local_vex_1vol_usd(None, S, now)["status"] == "unavailable"


def test_vex_local_fallback_via_merge_levels_unblocks_vanna():
    from app.engine import signal_inputs as si
    from datetime import date
    lv = si.merge_levels(date(2026, 12, 15), None, None, None, None, None, None, {"vex_1vol_usd": -5.0e8})
    assert lv["totals"]["vex_usd"] == -5.0e8 and lv["sources"]["vex_1vol_usd"] == "local_bs"
    st = {"iv_15m_diff_pts": -2.5, "vex_1vol_usd": lv["totals"]["vex_usd"], "avg_5m_stock_dollar_vol": 1e9, "spot": 100, "vwap": 99}
    r = sg.detect_vanna_crush(st)
    assert r["status"] == "ok" and r["signal"] is not None


def test_cancel_z_threshold_is_configurable():
    s = dict(spot=100, upper_noise=99, vwap=98, tide_5m_diff=1, local_spex=-2, spex_p85=1, call_wall_0dte=99)
    hi = {"status": "ok", "z": 3.0}
    lo = {"status": "ok", "z": 1.2}
    assert sg.detect_0dte_gamma_squeeze(s, hi, lo, None, 100)["signal"] is None                   # 规格 2.0：1.2 不够
    assert sg.detect_0dte_gamma_squeeze(s, hi, lo, None, 100, cancel_z_min=1.0)["signal"] is not None
    from app.config import Settings
    assert Settings.model_fields["SIG51_CANCEL_Z_MIN"].default == 2.0 and Settings.model_fields["SIG53_CHEX_PCT"].default == 80.0


def test_sparse_chain_metrics_pool_adjacent_buckets_only_when_provisional():
    svc = _mini_service()
    mi = {"flow_hist": {"chex_15m": {10: [1.0], 11: [2.0, 3.0], 9: [4.0]}, "tide_5m": {10: [1.0]}}}
    svc.s = SimpleNamespace(TOD_MIN_SAMPLES=2)
    assert sorted(svc._hist_for(mi, "chex_15m", 10)) == [1.0, 2.0, 3.0, 4.0]       # 同桶只有 1 天 → 并入 ±1 桶
    assert svc._hist_for(mi, "tide_5m", 10) == [1.0]                                 # 非链口径指标永不并桶
    svc.s = SimpleNamespace(TOD_MIN_SAMPLES=20)
    assert svc._hist_for(mi, "chex_15m", 10) == [1.0]                                # 严格规格口径：只用同桶
