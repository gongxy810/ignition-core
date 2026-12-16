"""信号 5.1–5.4（docs/specs/module3-5-surface-signals.md §5）与点位标签 U1–U4。纯内存。"""
from __future__ import annotations

import math

import pytest

from app.engine import signals as sg
from app.engine.labels import labels_from_chain, levels_from_dealer_gex

OK = lambda z: {"status": "ok", "z": z}  # noqa: E731
BASE51 = {"spot": 702.0, "upper_noise": 701.0, "lower_noise": 695.0, "vwap": 700.0, "tide_5m_diff": 1e6,
          "local_gex": -1e8, "call_wall_0dte": 705.0, "local_spex": 0.0, "spex_p85": 1.0, "vol_trigger": 698.0,
          "total_net_gex": 1e9}


def test_51_bullish_squeeze_and_gates():
    r = sg.detect_0dte_gamma_squeeze(BASE51, OK(2.6), OK(2.1), OK(0.0), 100)
    assert r["status"] == "ok" and r["signal"]["signal"] == "BULLISH_0DTE_GAMMA_SQUEEZE"
    assert r["signal"]["trailing_stop"] == 701.0                  # max(UpperNoise, VWAP)
    assert sg.detect_0dte_gamma_squeeze(BASE51, OK(2.4), OK(2.1), OK(0), 100)["signal"] is None  # Z < 2.50
    assert sg.detect_0dte_gamma_squeeze(BASE51, OK(2.6), OK(1.9), OK(0), 100)["signal"] is None  # 盘口未撤单
    alt = {**BASE51, "local_gex": 1e8, "spot": 706.0, "local_spex": -2.0}  # 图 346 支路
    assert sg.detect_0dte_gamma_squeeze(alt, OK(2.6), OK(2.1), OK(0), 100)["signal"] is not None
    assert sg.detect_0dte_gamma_squeeze(BASE51, OK(2.6), OK(2.1), OK(0), 5)["status"] == "suspended"
    assert sg.detect_0dte_gamma_squeeze(BASE51, OK(2.6), OK(2.1), OK(0), 381)["status"] == "suspended"
    miss = sg.detect_0dte_gamma_squeeze({**BASE51, "vwap": None}, OK(2.6), OK(2.1), OK(0), 100)
    assert miss["status"] == "unavailable" and miss["missing"] == ["vwap"]
    soft = sg.detect_0dte_gamma_squeeze({**BASE51, "tide_5m_diff": None}, OK(2.6), OK(2.1), OK(0), 100)
    assert soft["status"] == "ok" and soft["signal"] is None and soft["degraded"] == ["tide_5m_diff"]
    nobook = sg.detect_0dte_gamma_squeeze(BASE51, OK(2.6), {"status": "unavailable", "z": None}, OK(0), 100)
    assert nobook["status"] == "ok" and nobook["degraded"] == ["z_liq_otm_call"]
    ins = sg.detect_0dte_gamma_squeeze(BASE51, {"status": "insufficient_sample", "z": None}, OK(2.1), OK(0), 100)
    assert ins["status"] == "insufficient_sample" and ins["signal"] is None


def test_51_bearish_air_pocket():
    s = {**BASE51, "spot": 690.0, "vol_trigger": 698.0, "total_net_gex": -1e9, "tide_5m_diff": -1.0}
    r = sg.detect_0dte_gamma_squeeze(s, OK(-2.6), OK(0), OK(2.2), 100)
    assert r["signal"]["signal"] == "BEARISH_GAMMA_AIR_POCKET" and r["signal"]["trailing_stop"] == 695.0
    w = sg.near_positive_gamma_wall(690.0, "down", [689.0, 680.0, 700.0], [5e8, 1e8, 9e8])
    assert w["strike"] == 689.0 and w["warn"]                      # 0.145% < 0.20%


def _bars(highs, lows=None, closes=None):
    lows = lows or [h - 1 for h in highs]
    closes = closes or [h - 0.5 for h in highs]
    return [{"time": 60 * i, "open": c, "high": h, "low": l, "close": c} for i, (h, l, c) in enumerate(zip(highs, lows, closes))]


def test_52_pivots_and_bearish_divergence():
    highs = [100 + 0.1 * i for i in range(12)] + [99, 98.5] + [99] * 10 + [101 + 0.05 * i for i in range(10)] + [100, 99.5]
    bars = _bars(highs)
    hiro = {b["time"]: 1000.0 - (50.0 if b["time"] > 30 * 60 else 0.0) for b in bars}
    hp, _ = sg.find_pivots(bars, hiro.get, lambda t: 10.0)
    assert len(hp) >= 2 and hp[-1].price > hp[-2].price
    p1, p2 = hp[-2], hp[-1]
    st = {"total_net_gex": 1e9, "spot": p2.price, "vol_trigger": 90.0, "call_wall": p2.price, "put_wall": 80.0,
          "vwap_z": 2.5, "hiro_std_60m": 100.0, "hiro_5m": 5.0, "mean_abs_hiro_5m": 1.0}
    assert 10 <= p2.min_idx - p1.min_idx <= 90
    r = sg.detect_hiro_wall_divergence(hp, [], st)
    assert r["signal"]["signal"] == "BEARISH_CALL_WALL_DIVERGENCE"   # HIRO 降 50 > 0.15σ=15
    assert sg.detect_hiro_wall_divergence(hp, [], {**st, "total_net_gex": -1.0})["signal"] is None  # 负 Gamma 关闭
    assert sg.detect_hiro_wall_divergence(hp, [], {**st, "suppress_top": True})["signal"] is None   # 正股 RVOL 抑制
    d = sg.detect_hiro_wall_divergence(hp, [], {**st, "vwap_z": None})   # 单字段缺失：温和降级，不再「无数据」
    assert d["status"] == "ok" and d["signal"] is None and "vwap_z" in d["degraded"]
    d = sg.detect_hiro_wall_divergence([], [], {"spot": 700.0})             # VT / 总 GEX 缺：仍运行
    assert d["status"] == "ok" and set(d["degraded"]) == {"total_net_gex", "vol_trigger"}
    assert sg.detect_hiro_wall_divergence([], [], {})["status"] == "unavailable"   # 现价才是硬性输入
    # HIRO 60m 波动缺失时，仍可用 5m 流量萎缩（B 条件）判定
    only_b = sg.detect_hiro_wall_divergence(hp, [], {**st, "hiro_std_60m": None, "hiro_5m": 0.1})
    assert only_b["signal"]["signal"] == "BEARISH_CALL_WALL_DIVERGENCE"


def test_53_pin_score_and_eod_pin():
    ps = sg.pin_score(0.5, 700.0, 701.0, 5.0, 330)
    t1 = 0.30 * min(max((0.5 - 0.15) / 0.35 * 100, 0), 100)
    t2 = 0.25 * 100 * math.exp(-2 * (1 / 5) ** 2)
    t3 = 0.25 * 100 * (330 / 390) ** 1.5
    assert ps["score"] == pytest.approx(t1 + t2 + t3) and ps["formula_incomplete"] and ps["terms"][3] is None
    st = {"k_pin": 701.0, "k_pin_gex": 1e8, "pin_score": 75.0, "max_pain": 701.0, "chex_15m_usd": 1.0, "chex_p80": None,
          "total_net_gex": 1.0, "iv_30m_diff": -0.01, "spot": 700.0, "vwap": 699.0}
    r = sg.detect_charm_bid_and_eod_pin(st, 330)
    assert any(s["signal"] == "EOD_HIGH_CONVICTION_PIN" and s["aligned_with_max_pain"] for s in r["signals"])
    assert r["status"] == "ok" and r["missing"] == ["chex_p80"] and r["degraded"] == ["chex_p80"]  # Pin 子项仍可用
    lone = sg.detect_charm_bid_and_eod_pin(st, 250)                       # 只有 Charm 子项在窗口且缺 p80
    assert lone["status"] == "insufficient_sample" and lone["missing"] == ["chex_p80"]
    assert sg.detect_charm_bid_and_eod_pin({**st, "k_pin_gex": -1.0}, 330)["signals"] == []  # 图 286
    cb = sg.detect_charm_bid_and_eod_pin({**st, "chex_p80": 0.5}, 250)
    assert cb["signal"]["signal"] == "BULLISH_AFTERNOON_CHARM_BID"
    assert sg.detect_charm_bid_and_eod_pin({**st, "has_pm_catalyst": True}, 330)["status"] == "suspended"


def test_54_vanna_crush():
    st = {"iv_15m_diff_pts": -2.5, "vex_1vol_usd": -4e6, "avg_5m_stock_dollar_vol": 5e7, "spot": 701.0, "vwap": 700.0}
    r = sg.detect_vanna_crush(st)
    assert r["signal"]["est_dealer_buyback_usd"] == pytest.approx(1e7)  # 图 276：4e6 × 2.5
    assert sg.detect_vanna_crush({**st, "iv_15m_diff_pts": -1.9})["signal"] is None
    assert sg.detect_vanna_crush({**st, "avg_5m_stock_dollar_vol": 1e8})["signal"] is None  # < 15%
    assert sg.detect_vanna_crush({**st, "vex_1vol_usd": None})["status"] == "unavailable"
    d = sg.detect_vanna_crush({**st, "iv_15m_diff_pts": None, "vwap": None})   # 辅助字段缺：降级而非无数据
    assert d["status"] == "ok" and d["signal"] is None and set(d["degraded"]) == {"iv_15m_diff_pts", "vwap"}
    assert sg.WHALE_SWEEP_UNAVAILABLE["status"] == "unavailable"


def test_labels_u1_u3_from_chain():
    lv = {"status": "ok", "spot": 700.0, "call_wall": 720.0, "put_wall": 680.0, "abs_gamma": 705.0,
          "zero_gamma": {"value": 695.0}, "vol_trigger": {"value": 690.0},
          "gex_levels": {"levels": [{"strike": 710.0}, {"strike": 690.0}, {"strike": 702.0}, {"strike": 697.5}]}}
    lab = labels_from_chain(lv)
    assert lab["MAG"]["value"] == 705.0 and lab["SUP"]["value"] == 697.5 and lab["RES"]["value"] == 702.0
    lv2 = {**lv, "gex_levels": {"levels": [{"strike": 710.0}]}}
    lab2 = labels_from_chain(lv2)
    assert lab2["SUP"]["value"] == 680.0 and lab2["SUP"]["fallback"] and lab2["RES"]["value"] == 710.0
    assert labels_from_chain({"status": "no_source"})["MAG"]["value"] is None


DGEX = {"data": {"ticker": "SPX", "snapshot_at": "2026-12-04T21:00:07Z", "state": "open", "spot_usd": 7297.07,
                 "strikes": [{"strike_usd": 7300, "net_gex_usd": 1.9e8, "node_type": "king", "rank": 1},
                             {"strike_usd": 7295, "net_gex_usd": 3.6e7, "node_type": "gatekeeper", "rank": 2},
                             {"strike_usd": 7290, "net_gex_usd": 1.8e7, "node_type": None, "rank": 3}],
                 "summary": {"total_gex_usd": 2.5e8, "king_strike_usd": 7300, "gamma_flip_usd": 7286.58,
                             "call_wall_strike_usd": 7310, "put_wall_strike_usd": 7250}},
        "_meta": {"data_freshness_seconds": 3, "quota_remaining_pct": 90}}


def test_labels_u4_dealer_gex():
    lv = levels_from_dealer_gex(DGEX)
    lab = lv["labels"]
    assert lv["status"] == "ok" and lv["source"] == "nightwatch_dealer_gex"
    assert (lab["CW"]["value"], lab["PW"]["value"], lab["FLIP"]["value"], lab["MAG"]["value"]) == (7310, 7250, 7286.58, 7300)
    assert lab["SUP"]["value"] == 7295 and lab["RES"]["value"] == 7300
    assert lab["VT"]["status"] == "unavailable"
    only_below = {"data": {**DGEX["data"], "strikes": DGEX["data"]["strikes"][1:]}}
    assert levels_from_dealer_gex(only_below)["labels"]["RES"]["value"] == 7310  # 回退 CW


def test_flow_buckets_are_bucket_end_differences():
    """§4.1：每桶 = 桶末累计 − 上一桶末累计（桶内无点则不出值）。"""
    from types import SimpleNamespace
    from app.services.analytics_service import AnalyticsService
    day0 = 1_796_860_800  # 2026-12-10 00:00 挂钟
    t = lambda h, m: day0 + h * 3600 + m * 60  # noqa: E731
    pts = [(t(9, 31), 10.0), (t(9, 35), 30.0), (t(9, 36), 35.0), (t(9, 50), 20.0), (t(8, 0), 999.0)]
    series = [{"time": tt, "hiro_usd": v, "hiro_0dte_usd": v / 2, "ncp_otm": v, "npp_otm": 1.0} for tt, v in sorted(pts)]
    svc = AnalyticsService.__new__(AnalyticsService)
    svc.flow = SimpleNamespace(snapshot=lambda tk: {"series": series})
    fb = svc._flow_buckets("SPY", "2026-12-10")
    # 08:00 的 999 是盘前累计：不成桶，但作第 0 桶的基数
    assert fb["hiro_5m"] == {0: 30.0 - 999.0, 1: 35.0 - 30.0, 3: 20.0 - 35.0}
    assert fb["hiro_0dte_5m"][0] == 15.0 - 499.5 and fb["tide_5m"][0] == 29.0 - 998.0
