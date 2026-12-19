"""Flow Pulse（1.txt 验收 5 条）：假行情回放。"""
import pytest

from app.engine.flow_pulse import PULSE_BUCKET_MS, FlowEventTracker, calculate_flow_pulse

SPOT0 = 7000.0


def ev(ts, right, side, premium, strike, contracts=50, sweep=False):
    return {"ts": ts, "right": right, "side": side, "premium": premium, "strike": strike, "contracts": contracts, "sweep": sweep}


def frames(n=60, step=10, spot_path=None, per_frame=None):
    """n 帧，每帧 step 秒；per_frame(i, ts, spot) → 本帧新增成交。"""
    out = []
    for i in range(n):
        ts = 1_000.0 + i * step
        spot = spot_path(i) if spot_path else SPOT0
        out.append({"ts": ts, "spot": spot, "events": per_frame(i, ts, spot) if per_frame else []})
    return out


def bull_flow(i, ts, spot):
    k = round(spot / 5) * 5
    return [ev(ts, "C", "ask", 60_000, k + 5 * (i % 3), 80, sweep=True), ev(ts, "P", "bid", 20_000, k - 5, 30)]


def bear_flow(i, ts, spot):
    k = round(spot / 5) * 5
    return [ev(ts, "P", "ask", 60_000, k - 5 * (i % 3), 80, sweep=True), ev(ts, "C", "bid", 20_000, k + 5, 30)]


def test_warming_when_less_than_60s_or_2_frames():
    assert calculate_flow_pulse([], {})["state"] == "WARMING"
    assert calculate_flow_pulse(frames(n=1), {})["state"] == "WARMING"
    assert calculate_flow_pulse(frames(n=5, step=10), {})["state"] == "WARMING"       # 跨度 40s < 60s


def test_positive_gamma_plus10pt_call_chase_suppressed_to_watch():
    g = frames(spot_path=lambda i: SPOT0 + min(i, 59) * 10 / 59, per_frame=bull_flow)   # 10 分钟内 +10pt
    r = calculate_flow_pulse(g, {"net_gex": 5e8, "full_tape_active": True, "mins_to_close": 200})
    assert r["lead_side"] == "C" and r["spot_move_window"] >= 9.0
    assert r["state"] == "TREND_WATCH" and r["reason"] == "overextended_call_chase_suppressed"


def test_put_breakdown_needs_negative_gamma_or_deep_drop():
    g = frames(spot_path=lambda i: SPOT0 - min(i, 59) * 3 / 59, per_frame=bear_flow)    # 浅跌 −3pt
    pos = calculate_flow_pulse(g, {"net_gex": 5e8, "full_tape_active": True, "mins_to_close": 200})
    assert pos["lead_side"] == "P" and pos["state"] != "TREND_IGNITION"
    neg = calculate_flow_pulse(g, {"net_gex": -5e8, "full_tape_active": True, "mins_to_close": 200})
    assert neg["state"] == "TREND_IGNITION" and neg["direction"] == "down"


def test_fast_pivot_reversal_when_10m_band_still_bearish():
    # 前 8 分钟持续空头流 + 价格下跌，最近 90 秒转为强多头快流，现货自低点反弹 ≥1.5pt
    def path(i):
        return SPOT0 - 8 * min(i, 50) / 50 + (1.0 if i > 50 else 0) + 0.3 * max(i - 50, 0)

    def flow(i, ts, spot):
        k = round(spot / 5) * 5
        if i < 51:
            return [ev(ts, "P", "ask", 40_000, k - 5 * (i % 3), 120, sweep=False)]
        return [ev(ts, "C", "ask", 90_000, k + 5 * (i % 3), 60, sweep=True), ev(ts, "P", "bid", 60_000, k - 5, 40)]
    g = frames(spot_path=path, per_frame=flow)
    r = calculate_flow_pulse(g, {"net_gex": -5e8, "full_tape_active": True, "mins_to_close": 200, "top_nodes": [SPOT0 - 4]})
    assert r["lead_side"] == "C", r["scores"]
    assert r["state"] == "REVERSAL_CONFIRMED" and r["fast_pivot_reversal"] is True


def test_tracker_bucket_dedup_and_resonance_tiers():
    res = {"state": "TREND_IGNITION", "direction": "up", "lead_score": 70, "margin": 25, "spot": SPOT0}
    tr = FlowEventTracker()
    assert tr.offer(1_000_000, res) is not None
    assert tr.offer(1_000_000 + 60_000, res) is None                       # 同 5 分钟桶同 (state,direction)
    assert tr.offer(1_000_000 + PULSE_BUCKET_MS, res) is not None          # 下一桶
    assert tr.offer(1_000_000, {**res, "direction": "down"}) is not None   # 方向不同
    assert tr.offer(1_000_000, {**res, "state": "TREND_WATCH"}) is None
    # 共振分层
    g = frames(spot_path=lambda i: SPOT0 - 8 * min(i, 50) / 50 + 0.3 * max(i - 50, 0) + (1.0 if i > 50 else 0),
               per_frame=lambda i, ts, spot: ([ev(ts, "P", "ask", 40_000, round(spot / 5) * 5 - 5, 120)] if i < 51 else
                                              [ev(ts, "C", "ask", 90_000, round(spot / 5) * 5 + 5 * (i % 3), 60, sweep=True),
                                               ev(ts, "P", "bid", 60_000, round(spot / 5) * 5 - 5, 40)]))
    base = {"net_gex": -5e8, "full_tape_active": True, "mins_to_close": 200, "top_nodes": [SPOT0 - 4], "et_minute_of_day": 120}
    star = calculate_flow_pulse(g, {**base, "micro": {"alignment": "aligned"}})
    assert star["state"] == "REVERSAL_CONFIRMED" and star["resonance_tier"] == "REV_MICRO_CONFIRMED" and star["resonance_icon"] == "★"
    warn = calculate_flow_pulse(g, {**base, "micro": {"alignment": "opposed"}})
    assert warn["resonance_tier"] == "CAUTION_CONFLICT" and warn["resonance_icon"] == "⚠"
    early = calculate_flow_pulse(g, {**base, "et_minute_of_day": 30, "micro": {"alignment": "aligned"}})
    assert early["resonance_tier"] == "CAUTION_CONFLICT"                    # 10:30 前的反转
    assert calculate_flow_pulse(g, base)["resonance_tier"] == "STANDARD"


def test_net_flow_turns_causal_and_thresholds():
    from datetime import datetime, timezone
    from app.engine.flow_pulse import net_flow_turns
    base = 1_800_000_000 // 60 * 60

    def row(minute, right, side, prem):
        return {"occurred_at": datetime.fromtimestamp(base + minute * 60 + 10, timezone.utc).isoformat(), "right": right,
                "side": side, "premium_usd": prem, "asset_class": "option"}
    rows = [row(m, "P", "at_ask", 80_000) for m in range(0, 5)] + [row(m, "P", "at_bid", 120_000) for m in range(5, 12)]
    rows += [row(m, "C", "at_ask", 10_000) for m in range(0, 12)]            # Call 峰值 < 门槛 → 不出事件
    ev = net_flow_turns(rows, base - 60, base + 14 * 60)
    kinds = [e["kind"] for e in ev]
    assert kinds == ["P_TIDE_TURN_UP"] and ev[0]["peak_usd"] >= 100_000 and ev[0]["net_3m_usd"] <= 0
    # 因果：t1 提前到拐点之前 → 无事件
    assert net_flow_turns(rows, base - 60, base + 5 * 60) == []
    # 多腿不计
    assert net_flow_turns([{**r, "leg_count": 2} for r in rows], base - 60, base + 14 * 60) == []


def test_point_thresholds_scale_with_spot_spx_unchanged():
    """同一段行情按价位等比缩小 10 倍：SPY 的判定应与 SPX 一致；不缩放则走不进反转路径。"""
    from app.engine.flow_pulse import pt_scale
    assert pt_scale("SPX", 7000) == pt_scale("SPXW", 7000) == 1.0 and pt_scale("SPY", 600) == pytest.approx(0.1)

    def build(div):
        def path(i):
            return (6000 - 8 * min(i, 50) / 50 + (1.0 if i > 50 else 0) + 0.3 * max(i - 50, 0)) / div

        def flow(i, ts, spot):
            k = round(spot * div / 5) * 5
            if i < 51:
                return [ev(ts, "P", "ask", 40_000, (k - 5 * (i % 3)) / div, 120)]
            return [ev(ts, "C", "ask", 90_000, (k + 5 * (i % 3)) / div, 60, sweep=True), ev(ts, "P", "bid", 60_000, (k - 5) / div, 40)]
        return frames(spot_path=path, per_frame=flow)
    a = {"net_gex": -5e8, "full_tape_active": True, "mins_to_close": 200}
    spx = calculate_flow_pulse(build(1), a)
    spy = calculate_flow_pulse(build(10), {**a, "pt_scale": pt_scale("SPY", 600)})
    assert spx["state"] == spy["state"] == "REVERSAL_CONFIRMED" and spx["scores"] == spy["scores"]
    assert calculate_flow_pulse(build(10), a)["state"] != "REVERSAL_CONFIRMED"


def test_asymmetric_bid_telemetry_conditions():
    neg = {"net_gex": -5e8, "full_tape_active": True, "mins_to_close": 200}

    def run(evs, a=neg, path=None):
        return calculate_flow_pulse(frames(spot_path=path, per_frame=lambda i, ts, spot: evs(i, ts)), a)
    # ① 差额条件：3m Call 卖 − 买 ≥ 120k 且 > 1.2 倍
    cap = run(lambda i, ts: [ev(ts, "C", "bid", 20_000, 7005), ev(ts, "P", "ask", 5_000, 6995)])["bid_telemetry"]
    assert cap["call_bid_cap"] and cap["bear_bid_ask_confirm"] and cap["d3_call_sell"] == pytest.approx(360_000)
    # ② Bid 扫单 ≥ 2 档；③ 1 档但贴近节点 / 墙
    one = lambda i, ts: [ev(ts, "C", "bid", 100, 7005, sweep=True), ev(ts, "P", "ask", 100, 6995)]             # noqa: E731
    two = lambda i, ts: [ev(ts, "C", "bid", 100, 7000 + 5 * (i % 2), sweep=True), ev(ts, "P", "ask", 100, 6995)]   # noqa: E731
    assert run(two)["bid_telemetry"]["call_bid_cap"] is True
    assert run(one)["bid_telemetry"]["call_bid_cap"] is False
    assert run(one, {**neg, "top_nodes": [7005]})["bid_telemetry"]["call_bid_cap"] is True
    assert run(one, {**neg, "call_wall": 7005})["bid_telemetry"]["call_bid_cap"] is True
    # Put 托底：负 Gamma 必须已反弹 ≥ 1.5pt，正 Gamma 不要求
    floor = lambda i, ts: [ev(ts, "P", "bid", 20_000, 6995), ev(ts, "C", "ask", 20_000, 7005)]                  # noqa: E731
    assert run(floor)["bid_telemetry"]["put_bid_floor"] and not run(floor)["bid_telemetry"]["bull_bid_safe"]
    assert run(floor, path=lambda i: SPOT0 + (2 if i > 50 else 0))["bid_telemetry"]["bull_bid_safe"]
    assert run(floor, {**neg, "net_gex": 5e8})["bid_telemetry"]["bull_bid_safe"]


def test_trigger_gap_reports_missing_points_and_blockers():
    g = frames(spot_path=lambda i: SPOT0 + min(i, 59) * 10 / 59, per_frame=bull_flow)
    r = calculate_flow_pulse(g, {"net_gex": 5e8, "full_tape_active": True, "mins_to_close": 200})
    assert r["trigger"]["path"] == "ignition" and "call_chase" in r["trigger"]["blockers"]
    assert r["trigger"]["score_gap"] == max(0, 65 - r["lead_score"])


def test_otm_wing_flags_and_json_safe():
    import json
    from app.engine.flow_pulse import otm_wing_telemetry
    # 前 5m 少量、近 5m 放量；中虚值 0.7%、远虚值 1.5%
    def mk(right, dist):
        k = SPOT0 * (1 + dist if right == "C" else 1 - dist)
        return frames(n=72, per_frame=lambda i, ts, spot: [ev(ts, right, "ask", 5_000 if i > 41 else 500, k)])
    assert otm_wing_telemetry(mk("C", .007))["rally_otm_confirm"] is True
    far = otm_wing_telemetry(mk("P", .015), {"net_gex": -1})
    assert far["selloff_neg_gex"] is True and far["put_panic_warning"] is True and far["rally_otm_confirm"] is False
    assert otm_wing_telemetry(mk("P", .015), {"net_gex": 1})["selloff_neg_gex"] is False
    # 价内合约不算翼部；新进入窗口且首帧 ≥ $25k 视为轮换；前 5m 为 0 时倍数为 null，仍可序列化
    assert otm_wing_telemetry(mk("C", -.007))["rally_otm_confirm"] is False
    fresh = frames(n=72, per_frame=lambda i, ts, spot: [ev(ts, "C", "ask", 30_000, 7050)] if i > 50 else [])
    out = otm_wing_telemetry(fresh)
    assert out["rally_otm_confirm"] is False
    json.dumps(out, allow_nan=False)


def _fast_net(step, n=40):
    from app.engine.flow_pulse import _fast
    g = frames(n=n, step=step, per_frame=lambda i, ts, spot: [ev(ts, "C", "ask", 10_000, 7000, 10)])
    return _fast(g, g[-1]["ts"], SPOT0)


def test_gate1_fast_window_is_strict_60s_on_10s_frames():
    # 10 秒帧：锚帧取 t−60s，窗口内 6 笔 × $10k = $60k；旧逻辑会取到 t−90s 得 $90k（虚高 1.5 倍）
    f = _fast_net(10)
    assert f["fast_net_60s"] == pytest.approx(60_000)


def test_gate1_fast_window_scales_to_60s_only_when_span_over_90s():
    # 30 秒帧：锚帧恰为 t−60s，不折算 → 2 笔
    assert _fast_net(30)["fast_net_60s"] == pytest.approx(20_000)
    # 80 秒帧：跨度 80 ≤ 90 → 不折算（审计 P1-03：旧阈值 65s 会折成 $7.5k）
    assert _fast_net(80, n=6)["fast_net_60s"] == pytest.approx(10_000)
    # 95 秒帧：跨度 95 > 90 → 1 笔按 60/95 折算
    assert _fast_net(95, n=6)["fast_net_60s"] == pytest.approx(10_000 * 60 / 95)
    # 帧间隔 45s：t−45s 比 t−90s 更接近 t−60s，跨度 45 不折算 → 1 笔
    assert _fast_net(45, n=8)["fast_net_60s"] == pytest.approx(10_000)


# ---------------- 单边上涨日回踩再点火：call_chase 豁免（2026-12-17） ----------------
def _td_ctx(t, pts, net=1e6):
    """pts = [(几分钟前, 现货)]，升序（早→晚）。"""
    return {"series": [(t - m * 60.0, p) for m, p in pts], "net_day": net}


def _td_run(move=10.0, ctx_pts=None, net=1e6, flow=bull_flow, gex=5e8):
    g = frames(spot_path=lambda i: SPOT0 + min(i, 59) * move / 59, per_frame=flow)
    t = g[-1]["ts"]
    a = {"net_gex": gex, "full_tape_active": True, "mins_to_close": 200}
    if ctx_pts is not None:
        a["trend_ctx"] = _td_ctx(t, ctx_pts, net)
    return calculate_flow_pulse(g, a)


# 当日开盘 6980 → 回踩（44→30 分钟前 7012→7006，回落 6pt、低点 7006 > 日低 6980）→ 现价 7010：A、B 都成立
TD_GOOD = [(120, 6980), (90, 6995), (60, 7005), (44, 7012), (38, 7009), (30, 7006), (20, 7008), (12, 7009), (0, 7010)]


def test_trend_day_pullback_is_telemetry_only_call_chase_still_blocks():
    """审计 P0-03：回踩信息只读遥测，不再取消 Call 追高硬抑制。"""
    base = _td_run()                                   # 无上下文：被追涨拦截
    assert base["state"] == "TREND_WATCH" and base["scores"]["C"] >= 70 and base["margin"] >= 25 and base["aligned_gates"] >= 3, base
    r = _td_run(ctx_pts=TD_GOOD)
    assert r["state"] == "TREND_WATCH" and r["reason"] == "overextended_call_chase_suppressed"
    assert r["trend_day_pullback_eligible"] is True and "call_chase" in r["trigger"]["blockers"]
    assert "trend_day_pullback_waiver" not in r


@pytest.mark.parametrize("name,pts,net,move", [
    ("震荡日：较开盘涨幅不足 15pt", [(120, 7000), (90, 7004), (60, 7008), (44, 7012), (38, 7009), (30, 7006), (20, 7008), (12, 7009), (0, 7010)], 1e6, 10.0),
    ("现价在日内区间下部（< 70%）", [(120, 6980), (90, 7040), (60, 7050), (44, 7052), (38, 7040), (30, 7030), (20, 7020), (12, 7015), (0, 7010)], 1e6, 10.0),
    ("无回踩直线急拉", [(120, 6980), (90, 6990), (60, 6995), (44, 7000), (38, 7003), (30, 7006), (20, 7008), (12, 7009), (0, 7010)], 1e6, 10.0),
    ("回踩跌破日低（低点不抬高）", [(120, 6980), (90, 6995), (60, 7005), (44, 7012), (38, 6990), (30, 6980), (20, 7000), (12, 7009), (0, 7010)], 1e6, 10.0),
    ("期权净流为负", TD_GOOD, -1e6, 10.0),
    ("窗口位移 ≥ 22pt 极端逼空", TD_GOOD, 1e6, 23.0),
])
def test_trend_day_waiver_not_applied(name, pts, net, move):
    r = _td_run(move=move, ctx_pts=pts, net=net)
    assert r["state"] != "TREND_IGNITION", name
    assert "trend_day_pullback_eligible" not in r, name


def test_trend_day_waiver_needs_quality():
    r = _td_run(ctx_pts=TD_GOOD, flow=lambda i, ts, spot: [ev(ts, "C", "ask", 8_000, round(spot / 5) * 5, 5)])   # 低分
    assert r["scores"]["C"] < 70 and r["state"] != "TREND_IGNITION" and "trend_day_pullback_eligible" not in r


def test_trend_day_check_is_causal():
    from app.engine.flow_pulse import trend_day_check
    t = 10_000.0
    ctx = {"series": [(t - 3600, 6980), (t - 3000, 7000), (t - 2400, 7012), (t - 1800, 7006), (t - 600, 7009), (t + 600, 6000)], "net_day": 1.0}
    out = trend_day_check(ctx, 7010.0, t, 1.0)             # t 之后的未来点不得参与（否则日低变成 6000）
    assert out["a"] and out["b"]
    assert not trend_day_check({**ctx, "net_day": -1.0, "net_60m": 5.0}, 7010.0, t, 1.0)["a"]   # 只认 09:30 至今累计净流
