"""第四轮审计（docs/audit_round4_1txt.md）Batch 4 回归：Flow Pulse P0-01..06 + P1-03..08。合成数据，不碰 data/。"""
from datetime import datetime, timedelta

import numpy as np
import pytest

from app.engine import flow_pulse as fp
from app.engine.flow_pulse import _bid_telemetry, _fast, _gate1, calculate_flow_pulse, otm_wing_telemetry
from app.timeutil import ET
from tests.test_flow_pulse import SPOT0, _fast_net, _td_run, bull_flow, ev, frames, TD_GOOD
from tests.test_micro_service import FakeStore, FlatKlines, flow, svc

DAY = "2026-12-15"
OPEN = datetime(2026, 12, 15, 9, 30, tzinfo=ET)
T10 = datetime(2026, 12, 15, 10, 0, tzinfo=ET).timestamp()


def _npz(d, idx, sign, src_ts=None):
    head = [idx, 7000.0, 1, 0] + ([src_ts] if src_ts is not None else [])
    np.savez(d / f"{idx:03d}.npz", head=np.array(head, dtype=float), strike=np.array([6990.0, 7000.0, 7010.0]),
             iv=np.full(3, .15), rem=np.full(3, 300.0), Q=np.tile(np.array([[1.0], [5.0], [1.0]]) * sign, (1, 4)))


# ---------------- P0-01：GEX 因果 ----------------
def test_p0_01_archive_frame_at_100045_not_leaked_to_earlier_grid(tmp_path):
    from app.services.pulse_book import GexHistory
    d = tmp_path / "cache" / "heatmap_v2" / "SPX" / DAY
    d.mkdir(parents=True)
    _npz(d, 29, 1.0, src_ts=T10 - 30)              # 09:59:30 正 Gamma
    _npz(d, 30, -1.0, src_ts=T10 + 45)             # 10:00:45 翻负，归在 10:00 分钟桶
    g = GexHistory(tmp_path, "SPX", DAY, .04, .012)
    g.refresh()
    assert g.at(T10)["net"] > 0 and g.at(T10 + 30)["net"] > 0      # 10:00:00 / 10:00:30 格点看不到 10:00:45 的帧
    assert g.at(T10 + 45)["net"] < 0 and g.at(T10 + 45)["verified"] is True


def test_p0_01_legacy_minute_archive_only_after_bucket_end(tmp_path):
    from app.services.pulse_book import GexHistory
    d = tmp_path / "cache" / "heatmap_v2" / "SPX" / DAY
    d.mkdir(parents=True)
    _npz(d, 30, -1.0)                              # 旧格式：无来源时间
    g = GexHistory(tmp_path, "SPX", DAY, .04, .012)
    g.refresh()
    assert g.at(T10) is None and g.at(T10 + 30) is None
    assert g.at(T10 + 60)["net"] < 0 and g.at(T10 + 60)["verified"] is False


def _capture(monkeypatch):
    import app.services.pulse_book as pb
    seen = []

    def fake(gens, a):
        seen.append((round(OPEN.timestamp() + a["et_minute_of_day"] * 60.0, 3), dict(a)))
        return {"state": "NEUTRAL", "safety": "OBSERVATION_ONLY"}
    monkeypatch.setattr(pb, "calculate_flow_pulse", fake)
    return seen


def test_p0_01_live_fallback_rejects_frames_after_grid(monkeypatch):
    import app.services.pulse_book as pb
    seen = _capture(monkeypatch)
    b = pb.PulseBook("SPY", DAY, max_dte=1, gex=pb.GexHistory(None, "SPY", DAY, 0, 0))
    b.seen = set(range(0, 400))
    grid = T10
    live = {"ts": grid + 15, "net": -5e8, "nodes": [700.0], "call_wall": None, "put_wall": None}
    d0 = b.done = int((grid - 30 - b.t0) // 10)
    b.advance(grid + 3.5, lambda ts: 700.0, live_gex=lambda: live)
    a = dict(seen)[grid]
    assert a["gamma_state"] == "unknown" and "net_gex" not in a              # 10:00:15 的曝光不得用于 10:00:00
    seen.clear()
    b2 = pb.PulseBook("SPY", DAY, max_dte=1, gex=pb.GexHistory(None, "SPY", DAY, 0, 0))
    b2.seen = set(range(0, 400))
    b2.done = d0
    b2.advance(grid + 3.5, lambda ts: 700.0, live_gex=lambda: {**live, "ts": grid - 5})
    a2 = dict(seen)[grid]
    assert a2["gamma_state"] == "negative" and a2["gamma_source"]["ts"] == grid - 5
    seen.clear()
    b3 = pb.PulseBook("SPY", DAY, max_dte=1, gex=pb.GexHistory(None, "SPY", DAY, 0, 0))
    b3.seen, b3.done = set(range(0, 400)), d0
    b3.advance(grid + 3.5, lambda ts: 700.0, live_gex=lambda: {k: v for k, v in live.items() if k != "ts"})
    assert dict(seen)[grid]["gamma_state"] == "unknown"                       # 无时间戳的实时值一律拒绝


def test_p0_01_live_gex_uses_0dte_only_with_source_ts():
    s = svc()
    strikes = np.array([690.0, 700.0, 710.0])
    data = {"naive:oi": np.zeros((12, 3)), "orderflow": None}
    from app.services.micro_service import _GEX_IDX
    data["naive:oi"][_GEX_IDX] = [-1.0, 3.0, 2.0]
    s.expo.frame = {"ts": T10, "spot": 700.0, "scopes": {"all": {"status": "ok", "strikes": strikes, "data": data}}}
    assert s._live_gex("SPY") is None                                       # 没有 0DTE 口径：不退到全到期
    s.expo.frame["scopes"]["0dte"] = {"status": "ok", "strikes": strikes, "data": data}
    g = s._live_gex("SPY")
    assert g["ts"] == T10 and g["net"] == pytest.approx(4.0) and g["call_wall"] == 700.0 and g["put_wall"] == 690.0


# ---------------- P0-02：现货因果 ----------------
def test_p0_02_no_klines_never_backfills_future_spot():
    s = svc()
    chain_ts = (OPEN + timedelta(minutes=90)).timestamp()
    at = s._spot_at_fn("SPY", DAY, (700.0, chain_ts))
    assert at(OPEN.timestamp() + 10) is None                               # 开盘后 10 秒拿不到 11:00 的链现货
    assert at(chain_ts - 1) is None
    assert at(chain_ts) == 700.0 and at(chain_ts + 30) == 700.0 and at(chain_ts + 120) is None
    assert s._spot_at_fn("SPY", DAY, None)(chain_ts) is None


def test_p0_02_pulse_without_klines_reports_warming_not_fake_spot():
    s = svc(flow(OPEN, 30))
    s._chains["SPY"] = (None, 700.0, OPEN + timedelta(minutes=90))
    out = s.pulse_view("SPY", wait_s=30)
    assert out["pulse"]["state"] == "WARMING" and out["frames"] == 0


# ---------------- P0-03：Call 追高硬抑制不被豁免 ----------------
@pytest.mark.parametrize("move,gex,mtc,blocked", [
    (10.0, 5e8, 200, True),        # ≥10pt：一律拦截
    (10.0, -5e8, 200, True),       # ≥10pt 负 Gamma 也拦
    (9.2, 5e8, 200, True),         # ≥9pt 且非负 Gamma
    (9.2, -5e8, 30, True),         # ≥9pt 尾盘
    (9.2, -5e8, 200, False),       # ≥9pt 负 Gamma 非尾盘：不属 chase
])
def test_p0_03_call_chase_hard_block_ignores_trend_waiver(move, gex, mtc, blocked):
    g = frames(spot_path=lambda i: SPOT0 + min(i, 59) * move / 59, per_frame=bull_flow)
    t = g[-1]["ts"]
    a = {"net_gex": gex, "full_tape_active": True, "mins_to_close": mtc,
         "trend_ctx": {"series": [(t - m * 60.0, p) for m, p in TD_GOOD], "net_day": 1e6}}
    r = calculate_flow_pulse(g, a)
    if blocked:
        assert r["state"] != "TREND_IGNITION" and "call_chase" in r["trigger"]["blockers"]
    else:
        assert "call_chase" not in r.get("trigger", {}).get("blockers", [])
    assert "trend_day_pullback_waiver" not in r


# ---------------- P0-04：bulk→tail 修订不重复计账 ----------------
def _book(store):
    import app.services.pulse_book as pb
    b = pb.PulseBook("SPY", DAY, max_dte=1, gex=pb.GexHistory(None, "SPY", DAY, 0, 0))
    b.ingest(store)
    return b


def _tot(b, side=None):
    return sum(v[0] for f in b.frames.values() for k, v in f.items() if side is None or k[1] == side)


@pytest.mark.parametrize("new_side,want", [("at_ask", {"ask": 80_000}), ("at_bid", {"bid": 80_000})])
def test_p0_04_revision_across_bulk_tail_boundary(monkeypatch, new_side, want):
    import app.services.pulse_book as pb
    monkeypatch.setattr(pb, "TAIL_ROWIDS", 3)
    monkeypatch.setattr(pb, "CHUNK_ROWIDS", 2)
    st = FakeStore(flow(OPEN, 0.1, every=30, aggregate_id="x", premium_usd=50_000)
                   + flow(OPEN + timedelta(minutes=5), 1, every=10))           # 足够多后续行把 x 推进批量段
    b = _book(st)
    assert 0 in {x for x in b._bulk} or b._bulk                              # x 所在帧只留下分组总量
    first = {k[1]: v[0] for f in b.frames.values() for k, v in f.items() if f is b.frames.get(min(b.frames))}
    assert sum(first.values()) == 50_000
    st.put(flow(OPEN, 0.1, every=30, aggregate_id="x", premium_usd=80_000, side=new_side))   # REPLACE：新 rowid 落入尾段
    b.ingest(st)
    f0 = b.frames[min(b.frames)]
    got = {k[1]: v[0] for k, v in f0.items() if v[0]}
    assert got == want                                                       # 不是 $130k
    m = int(OPEN.timestamp() // 60)
    assert b.minutes["C"][m] == pytest.approx(80_000 if new_side == "at_ask" else -80_000)


def test_p0_04_rebuilt_frame_then_tracks_ids():
    import app.services.pulse_book as pb
    st = FakeStore(flow(OPEN, 0.1, every=30, aggregate_id="y", premium_usd=50_000))
    b = _book(st)
    b._bulk.add(min(b.frames))                                               # 模拟该帧只有总量
    st.put(flow(OPEN, 0.1, every=30, aggregate_id="y", premium_usd=60_000))
    b.ingest(st)
    st.put(flow(OPEN, 0.1, every=30, aggregate_id="y", premium_usd=70_000))
    b.ingest(st)
    assert _tot(b) == 70_000 and min(b.frames) not in b._bulk and "y" in b.ids


# ---------------- P0-05：Gamma 三态 ----------------
def _floor_gens(bounce):
    def path(i):
        return SPOT0 - 3 + (bounce if i == 59 else 0)

    def flow_(i, ts, spot):
        out = [ev(ts, "P", "bid", 5_000, 7000, 10, sweep=True), ev(ts, "P", "bid", 5_000, 6995, 10, sweep=True),
               ev(ts, "C", "ask", 10_000, 7000, 10)]
        return out
    return frames(spot_path=path, per_frame=flow_)


@pytest.mark.parametrize("a,bounce,safe", [
    ({}, 0.0, False),                                   # 缺 Gamma = unknown：未反弹必须拦截（旧实现当作非负放行）
    ({"gamma_state": "unknown"}, 0.0, False),
    ({}, 2.0, True),                                    # unknown 但已反弹 ≥ 1.5pt
    ({"net_gex": 5e8}, 0.0, True),                      # 可靠非负：免反弹校验
    ({"net_gex": -5e8}, 0.0, False),
])
def test_p0_05_put_bid_floor_requires_bounce_when_gamma_unknown(a, bounce, safe):
    g = _floor_gens(bounce)
    t, spot = g[-1]["ts"], g[-1]["spot"]
    bid = _bid_telemetry(g, t, spot, 1.0, a, bounce, 1.0)
    assert bid["put_bid_floor"] is True and bid["bull_bid_safe"] is safe
    assert fp.gamma_state(a) == ("unknown" if "net_gex" not in a else "non_negative" if a["net_gex"] > 0 else "negative")


def test_p0_05_unknown_gamma_never_gets_negative_gamma_bonus():
    g = frames(per_frame=bull_flow)
    r_unknown = calculate_flow_pulse(g, {"full_tape_active": True, "mins_to_close": 200})
    r_neg = calculate_flow_pulse(g, {"net_gex": -5e8, "full_tape_active": True, "mins_to_close": 200})
    assert r_unknown["gamma_state"] == "unknown" and r_unknown["short_gamma"] is False
    assert r_neg["gates"]["C"]["g4"] >= r_unknown["gates"]["C"]["g4"]


# ---------------- P0-06：回放口径 ----------------
def test_p0_06_replay_mode_labels():
    s = svc(flow(OPEN, 30), klines=FlatKlines())
    live = s.pulse_view("SPY", wait_s=30)
    hist = s.pulse_view("SPY", "2026-12-14", wait_s=30)
    assert live["replay_mode"] == "live_incremental"
    assert hist.get("replay_mode", "event_time_final") == "event_time_final"


# ---------------- P1-03：Gate 1 ----------------
def test_p1_03_gate1_80s_not_scaled_95s_scaled():
    assert _fast_net(80, n=6)["fast_net_60s"] == pytest.approx(10_000)       # 旧 65s 阈值 → $7.5k
    assert _fast_net(95, n=6)["fast_net_60s"] == pytest.approx(10_000 * 60 / 95)
    assert _fast_net(65, n=8)["fast_net_60s"] == pytest.approx(10_000)
    assert _fast_net(90, n=6)["fast_net_60s"] == pytest.approx(10_000)       # 恰 90s：不折算


def test_p1_03_zero_history_accel_not_full_score():
    g = frames(n=40, per_frame=lambda i, ts, spot: [ev(ts, "C", "ask", 10_000, 7000, 10)] if i >= 34 else [])
    f = _fast(g, g[-1]["ts"], SPOT0)
    assert f["vol_accel"] is None                                            # 5m 基线为 0：未就绪，不是 2.0
    full = {"fast_ratio": 1.0, "fast_net_60s": 70_000, "vol_accel": None}
    assert _gate1(full, "C", True) == 16 + 5 + 0
    short = frames(n=20, per_frame=lambda i, ts, spot: [ev(ts, "C", "ask", 10_000, 7000, 10)])
    assert _fast(short, short[-1]["ts"], SPOT0)["vol_accel"] is None         # 基线覆盖不足


# ---------------- P1-04：Gate 2 历史比率 ----------------
def test_p1_04_hist_ratio_uses_spot_at_t_minus_180_and_none_when_unobserved():
    # 旧成交 K=100 在历史现货 100 的 ATM 带内；现货移到 101 后用当前中心会把它筛掉
    gens = [{"ts": 1000.0 + 10 * i, "spot": 100.0 if i <= 41 else 101.0,
             "events": [ev(1000.0 + 10 * i, "C", "ask", 1_000, 100.0)] if 15 <= i <= 35 else []} for i in range(60)]
    t = gens[-1]["ts"]
    assert fp._ratio_hist(gens, t) == pytest.approx(1.0)
    assert fp._ratio_at(gens, t - 180, 101.0) == 0.0                         # 旧口径
    assert fp._ratio_hist(gens[-15:], gens[-1]["ts"]) is None               # t−180 前无观测：未观测 ≠ 0
    r = calculate_flow_pulse(gens[-15:], {"net_gex": 1.0})
    assert all(r["gates"][s]["signed_ratio_delta_3m"] is None for s in "CP")


# ---------------- P1-05：半日市 ----------------
def test_p1_05_half_day_session_bounds():
    from app.services.pulse_book import session_bounds
    t0, t1 = session_bounds("2026-11-27")
    assert t1 - t0 == 210 * 60                                               # 09:30 → 13:00
    assert session_bounds(DAY)[1] - session_bounds(DAY)[0] == 390 * 60


# ---------------- P1-06：Gate 4 近墙单档扫单 ----------------
def test_p1_06_single_bid_sweep_must_be_near_the_level():
    def mk(strike):
        return frames(per_frame=lambda i, ts, spot: [ev(ts, "P", "bid", 1_000, strike, 1, sweep=True)] if i == 55 else [])
    a = {"put_wall": 7000.0, "net_gex": 5e8}
    near = mk(7000.0)
    far = mk(6935.0)                                                         # 带内（±1%）但离墙 65pt
    t = near[-1]["ts"]
    assert _bid_telemetry(near, t, SPOT0, 1.0, a, 0.0, 1.0)["put_bid_floor"] is True
    assert _bid_telemetry(far, t, SPOT0, 1.0, a, 0.0, 1.0)["put_bid_floor"] is False
    assert _bid_telemetry(near, t, SPOT0, 1.0, {"net_gex": 5e8}, 0.0, 1.0)["put_bid_floor"] is False   # 无墙 / 节点


def test_p1_06_pulse_book_wires_walls(monkeypatch, tmp_path):
    import app.services.pulse_book as pb
    seen = _capture(monkeypatch)
    d = tmp_path / "cache" / "heatmap_v2" / "SPY" / DAY
    d.mkdir(parents=True)
    _npz(d, 20, 1.0, src_ts=T10 - 600)
    g = pb.GexHistory(tmp_path, "SPY", DAY, 0, 0)
    b = pb.PulseBook("SPY", DAY, max_dte=1, gex=g)
    b.load_gex()
    b.seen = set(range(0, 400))
    b.done = int((T10 - 30 - b.t0) // 10)
    b.advance(T10 + 3.5, lambda ts: 7000.0)
    a = dict(seen)[T10]
    assert "call_wall" in a and "put_wall" in a and a["gamma_source"]["time_verified"] is True


# ---------------- P1-07 / P1-08：翼部 ----------------
def _wing(events_fn, n=72):
    return frames(n=n, per_frame=events_fn)


def test_p1_08_zero_baseline_is_not_a_2x_hit():
    k = SPOT0 * 1.007
    g = _wing(lambda i, ts, spot: [ev(ts, "C", "ask", 20_000, k)] if i in (50, 60) else [])
    out = otm_wing_telemetry(g)
    band = out["bands"]["C_mid"]
    assert band["prev_buy_5m"] == 0 and band["hit"] is False and band["new_active"] is True
    assert out["rally_otm_confirm"] is False


def test_p1_08_boundary_1_10pct_is_mid():
    k = SPOT0 * 1.011                                                        # 恰 1.10%
    g = _wing(lambda i, ts, spot: [ev(ts, "C", "ask", 5_000 if i > 41 else 500, k)])
    b = otm_wing_telemetry(g)["bands"]
    assert b["C_mid"]["buy_5m"] > 0 and b["C_far"]["buy_5m"] == 0


def test_p1_07_wing_key_includes_expiry_and_filters_future():
    k = SPOT0 * 1.007

    def two_exp(i, ts, spot):
        if i in (55,):
            return [{**ev(ts, "C", "ask", 20_000, k), "expiry": 0}, {**ev(ts, "C", "ask", 20_000, k), "expiry": 1}]
        if i == 30:
            return [{**ev(ts, "C", "ask", 9_000, k), "expiry": 0}]
        return []
    b = otm_wing_telemetry(_wing(two_exp))["bands"]["C_mid"]
    assert b["buy_5m"] == 40_000                                             # 各自首帧 $20k < $25k，不被合并成「轮换」误删
    g = _wing(lambda i, ts, spot: [ev(ts, "C", "ask", 20_000, k)] if i == 60 else [])
    g[60]["events"].append(ev(g[-1]["ts"] + 1, "C", "ask", 10_000, k))        # 首帧混入 t+1 的未来成交
    b2 = otm_wing_telemetry(g)["bands"]["C_mid"]
    assert b2["buy_5m"] == 20_000


def test_p1_08_spot_none_or_nonpositive_guard():
    g = _wing(lambda i, ts, spot: [])
    g[-1]["spot"] = None
    assert otm_wing_telemetry(g)["state"] == "NO_SPOT"
    g[-1]["spot"] = 0.0
    assert otm_wing_telemetry(g)["state"] == "NO_SPOT"
