"""埋伏结构标尺：多空标尺 / R:R / 状态判定 / IFVG / 合约评级 / 调度配额。纯函数 + MockTransport，0 units，不碰 data/。"""
from __future__ import annotations

from datetime import date, datetime, timedelta

import httpx
import pytest

from app.bus import Hub
from app.engine.labels import levels_from_dealer_gex
from app.scanner.ambush import build_card, detect_ifvg, pick_contract, resample, rr_of, trigger_status
from app.scanner.service import ScannerService
from app.sources.nightwatch import NightwatchClient
from app.timeutil import ET
from tests.test_signals import DGEX

IN = datetime(2026, 12, 10, 11, 0, tzinfo=ET)
SAT = datetime(2026, 12, 12, 11, 0, tzinfo=ET)


def _lv(spot):
    return levels_from_dealer_gex({"data": {**DGEX["data"], "spot_usd": spot}})


def test_trigger_status_long_short():
    assert trigger_status("LONG", 100.0, 100.0) == "已站上枢轴"
    assert trigger_status("LONG", 99.8, 100.0) == "临近触发位"       # 0.2% ≤ 0.3%
    assert trigger_status("LONG", 99.0, 100.0) == "等待触发"
    assert trigger_status("SHORT", 100.0, 100.0) == "已跌破枢轴"
    assert trigger_status("SHORT", 100.25, 100.0) == "临近触发位"
    assert trigger_status("SHORT", 101.0, 100.0) == "等待触发"
    assert trigger_status("LONG", None, 100.0) is None


def test_rr_formula():
    assert rr_of(100, 98, 103.2) == 1.6
    assert rr_of(100, 102, 96) == 2.0
    assert rr_of(100, 100, 103) is None and rr_of(None, 1, 2) is None


def test_long_card_above_flip_uses_structure():
    # spot 7297 > FLIP 7286.58；SUP 7295 / MAG 7300 / RES 7300 / CW 7310 / PW 7250
    c = build_card("SPX", spot=7297.07, change_pct=0.1, levels=_lv(7297.07), em1d=40.0, flow_bias=1e6)
    assert c["direction"] == "LONG"
    assert c["entry"] == 7295 and c["status"] == "已站上枢轴"            # ≤ 现价的最高枢轴（SUP）
    assert c["sl"] == 7286.58 or c["sl"] < c["entry"]
    assert c["tp1"] > c["entry"] and c["tp2"] > c["tp1"]
    assert c["sl"] < c["entry"] < c["tp1"] < c["tp2"]
    assert c["rr"] == rr_of(c["entry"], c["sl"], c["tp1"])
    assert c["tags"]["gex_regime"] == "正GEX钉住" and c["tags"]["dark_pool"] is None
    assert c["scenario_primary_pct"] > c["scenario_secondary_pct"]


def test_short_card_mirror_order():
    c = build_card("SPX", spot=7270.0, change_pct=-0.4, levels=_lv(7270.0), em1d=40.0, flow_bias=-1e6)
    assert c["direction"] == "SHORT"
    assert c["entry"] == 7286.58                                         # ≥ 现价的最低枢轴（FLIP）
    assert c["tp2"] < c["tp1"] < c["entry"] < c["sl"]
    assert c["status"] == "已跌破枢轴"                                    # 做空：spot ≤ entry


def test_no_structure_returns_card_with_nulls():
    c = build_card("META", spot=660.0, change_pct=None, levels=None)
    assert c["status_code"] == "no_structure" and c["entry"] is None and c["rr"] is None and c["symbol"] == "META"


def _bars(seq):
    return [{"time": 1000 + 300 * i, "open": o, "high": h, "low": low, "close": c} for i, (o, h, low, c) in enumerate(seq)]


def test_ifvg_bull_gap_inverted_to_bear():
    b = _bars([(10, 11, 9, 10.5), (10.5, 13, 10.5, 12.8), (13, 14, 12, 13.5), (13, 13.2, 10, 10.2)])
    # 缺口：low[2]=12 > high[0]=11 → 看涨 FVG [11, 12]；之后收 10.2 < 11 → 看跌 IFVG
    f = detect_ifvg(b)
    assert f == {"side": "bear", "top": 12, "bottom": 11, "time": b[3]["time"]}
    assert detect_ifvg(b[:3]) is None


def test_resample_buckets():
    one = [{"time": 34200 + 60 * (i + 1), "open": i, "high": i + 1, "low": i - 1, "close": i + 0.5} for i in range(10)]
    r = resample(one, 5)
    assert len(r) == 2 and r[0]["open"] == 0 and r[0]["close"] == 4.5 and r[0]["high"] == 5 and r[1]["low"] == 4


def test_pick_contract_and_grade():
    today = date(2026, 12, 10)
    rows = [
        {"expiry": today + timedelta(days=8), "strike": 670, "right": "C", "delta": 0.48, "bid": 5.0, "ask": 5.1,
         "volume": 900, "oi": 5000},
        {"expiry": today + timedelta(days=8), "strike": 675, "right": "C", "delta": 0.38, "bid": 3.0, "ask": 3.05,
         "volume": 900, "oi": 5000},                                         # Δ 不在区间
        {"expiry": today + timedelta(days=2), "strike": 665, "right": "C", "delta": 0.5, "bid": 4.0, "ask": 4.01,
         "volume": 9, "oi": 9},                                              # DTE 不在区间
        {"expiry": today + timedelta(days=8), "strike": 660, "right": "P", "delta": -0.45, "bid": 4.0, "ask": 4.5,
         "volume": 100, "oi": 100},
    ]
    c = pick_contract(rows, "LONG", today)
    assert c["strike"] == 670 and c["grade"] == "A+"
    p = pick_contract(rows, "SHORT", today)
    assert p["strike"] == 660 and p["grade"] == "B"
    card = build_card("SPY", spot=7297.07, change_pct=0.0, levels=_lv(7297.07), em1d=40.0, contract=c)
    assert card["tags"]["greeks_grade"] == "Greeks A+"
    assert card["tags"]["option_contract"].startswith("SPY 12/18 $670C $")


# ---------------- 调度：独立配额桶、仅盘中、链路径仍禁 ----------------
def _svc(settings, now, **upd):
    calls = []

    def handler(req: httpx.Request):
        calls.append(req.url.path)
        return httpx.Response(200, json=DGEX)

    s = settings.model_copy(update={"NIGHTWATCH_ENABLED": True, "DEALER_GEX_API_KEY": "k", "SCANNER_TICKERS": "SPY,QQQ", "SCANNER_PAID_GEX": True,
                                    **upd})
    client = NightwatchClient(s, transport=httpx.MockTransport(handler), now_fn=lambda: now)
    svc = ScannerService(s, Hub(), client, now_fn=lambda: now, quote_fn=lambda t: {"spot": 7297.07, "prev_close": 7290},
                         bars_fn=lambda t: [])
    return svc, client, calls


@pytest.mark.asyncio
async def test_scanner_gex_schedule_and_quota(settings):
    """扫描池（非核心）180 s 错峰；与主图共用 dealer_gex 配额桶；核心三标的不在扫描器里请求。"""
    svc, client, calls = _svc(settings, IN, SCANNER_GEX_DAILY_QUOTA=3, SCANNER_GEX_INTERVAL_SEC=600,
                              SCANNER_TICKERS="SPX,SPY,QQQ", DEALER_GEX_TICKERS="SPX")
    await svc.tick(0.0)                                                      # 首轮错峰：SPY 立即、QQQ 推迟 300 s
    assert calls == ["/v1/derived/dealer-gex/SPY/live"]
    await svc.tick(299.0)
    assert len(calls) == 1
    await svc.tick(300.0)
    assert calls[-1] == "/v1/derived/dealer-gex/QQQ/live"
    await svc.tick(600.0)                                                    # SPY 第 2 次 → 3 units
    await svc.tick(900.0)                                                    # QQQ 第 2 次 → 超配额
    assert len(calls) == 3 and client.units_by_bucket["dealer_gex"] == 3
    assert "SPX" not in "".join(calls)                                       # 核心标的不重复请求
    assert any("上限" in v for v in svc.last_error.values())
    res = svc.compute()
    assert [c["symbol"] for c in res["cards"]][:2] == ["SPY", "QQQ"] and res["cards"][0]["status_code"] == "ok"
    assert res["cards"][-1]["symbol"] == "SPX" and res["cards"][-1]["status_code"] == "no_structure"  # 无结构排后
    await client.aclose()


@pytest.mark.asyncio
async def test_scanner_premarket_warmup_once(settings):
    pre = datetime(2026, 12, 10, 9, 0, tzinfo=ET)
    svc, client, calls = _svc(settings, pre)
    for t in range(0, 3000, 60):
        await svc.tick(float(t))
    assert sorted(calls) == ["/v1/derived/dealer-gex/QQQ/live", "/v1/derived/dealer-gex/SPY/live"]
    await client.aclose()


@pytest.mark.asyncio
async def test_scanner_closed_market_no_request_but_cards(settings):
    svc, client, calls = _svc(settings, SAT)
    await svc.tick(0.0)
    assert calls == []
    svc._gex = {"SPY": {"levels": _lv(7297.07), "fetched_at": "2026-12-10T15:55:00-05:00"}}
    svc._save_state()
    svc2, client2, _ = _svc(settings, SAT)                                   # 重启后从缓存恢复
    res = svc2.compute()
    assert len(res["cards"]) == 2
    assert res["cards"][0]["symbol"] == "SPY" and res["cards"][0]["status_code"] == "ok"
    assert res["cards"][1]["status_code"] == "no_structure"
    await client.aclose()
    await client2.aclose()


@pytest.mark.asyncio
async def test_scanner_incremental_and_snapshot_restore(settings):
    """每算完 1 只就更新内存快照（未算的标 pending）；落盘 scanner_snapshot.json，重启立即恢复、秒回。"""
    svc, client, _ = _svc(settings, SAT)
    seen = []
    orig = svc._publish
    svc._publish = lambda cards, todo, prev: seen.append([c.get("pending", False) for c in orig(cards, todo, prev)["cards"]]) or svc._result
    res = svc.compute()
    assert seen[0].count(True) == len(svc.s.scanner_tickers()) - 1 and not any(seen[-1])
    assert not res["partial"]
    svc._save_snapshot()
    assert (settings.data_root / "cache" / "scanner_snapshot.json").is_file()
    svc2, client2, _ = _svc(settings, SAT)
    snap = svc2.snapshot()                                                   # 未计算，直接从磁盘快照
    assert snap["from_snapshot"] and len(snap["cards"]) == len(res["cards"])
    await client.aclose()
    await client2.aclose()


@pytest.mark.asyncio
async def test_scanner_snapshot_skeleton_when_empty(settings):
    svc, client, _ = _svc(settings, SAT)
    r = svc.snapshot()
    assert r["status"] == "warming" and all(c["pending"] for c in r["cards"])
    await client.aclose()


async def test_scanner_paid_disabled(settings):
    svc, client, calls = _svc(settings, IN, SCANNER_PAID_GEX=False)
    await svc.tick(0)
    await svc.tick(1200)
    assert calls == [] and client.units_used == 0
    await client.aclose()
