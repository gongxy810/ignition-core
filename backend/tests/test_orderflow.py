"""规格 2.1 分类器 + 规格 2.3 HIRO / Market Tide 测试；含真实 12-10 flow 抽样回放（只读 parquet，0 units）。"""
from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from app.engine.orderflow import (TIDE_CAP_USD, OrderflowEngine, Print, classify_option_tick,
                                  print_from_nightwatch)
from app.timeutil import ET
from tests.conftest import REAL_DATA


@pytest.mark.parametrize("args,expected", [
    ((1.0, 1.2, 1.0, 0, 0, None), (0, 0, "INVALID_QUOTE")),
    ((0.05, 0.0, 0.05, 0, 0, None), (1, 1, "AT_ASK_ZERO_BID")),
    ((0.03, 0.0, 0.05, 0, 0, 0.02), (0, 1, "SUB_ASK_ZERO_BID")),
    ((5.0, 1.0, 1.2, 0, 0, None), (0, 0, "OUTLIER")),
    ((1.25, 1.0, 1.2, 0, 0, None), (1, 1, "ABOVE_ASK")),
    ((1.15, 1.0, 1.2, 0, 0, None), (1, 1, "AT_NEAR_ASK")),
    ((0.95, 1.0, 1.2, 0, 0, None), (-1, -1, "BELOW_BID")),
    ((1.05, 1.0, 1.2, 0, 0, None), (-1, -1, "AT_NEAR_BID")),
    ((1.11, 1.0, 1.2, 0, 0, None), (1, 1, "INSIDE_BUY")),
    ((1.09, 1.0, 1.2, 0, 0, None), (-1, -1, "INSIDE_SELL")),
    ((1.1, 1.0, 1.2, 90, 10, None), (0, -1, "MID_MICRO_SELL")),
    ((1.1, 1.0, 1.2, 10, 90, None), (0, 1, "MID_MICRO_BUY")),
    ((1.1, 1.0, 1.2, 0, 0, 1.05), (0, 1, "MID_TICK_UP")),
    ((1.1, 1.0, 1.2, 0, 0, 1.15), (0, -1, "MID_TICK_DOWN")),
    ((1.1, 1.0, 1.2, 0, 0, None), (0, 0, "MID_UNCLASSIFIED")),
])
def test_classifier_branches(args, expected):
    assert classify_option_tick(*args) == expected


T0 = datetime(2026, 12, 10, 15, 0, 30, tzinfo=ET)
EXP = date(2026, 12, 10)


def P(uid, call=True, price=1.2, bid=1.0, ask=1.2, size=10, ts=T0, strike=700.0, exp=EXP, **kw):
    base = dict(uid=uid, ticker="SPY", contract=f"C{strike}{call}{exp}", expiry=exp, is_call=call, strike=strike,
                price=price, size=size, bid=bid, ask=ask, spot=700.0, iv=0.2, ts=ts)
    base.update(kw)
    return Print(**base)


def test_hiro_signs_and_0dte():
    e = OrderflowEngine(delta_lookup=lambda *a: 0.5 if a[2] else -0.4)
    e.ingest(P("a", call=True, price=1.2))                 # 买 Call → 做市商买股 → +
    s = e.snapshot("SPY")["hiro"]
    assert s["call_shares"] == pytest.approx(10 * 100 * 0.5) and s["total_usd"] == pytest.approx(500 * 700)
    e.ingest(P("b", call=False, price=1.2))                # 买 Put（Δ<0）→ −
    assert e.snapshot("SPY")["hiro"]["put_shares"] == pytest.approx(10 * 100 * -0.4)
    e.ingest(P("c", call=True, price=1.0, exp=date(2026, 12, 18)))  # 卖 Call → −，非 0DTE
    h = e.snapshot("SPY")["hiro"]
    assert h["call_shares"] == pytest.approx(0.0)
    assert h["hiro_0dte_shares"] == pytest.approx(500 - 400)


def test_tide_mid_excluded_but_hiro_uses_tick_test():
    e = OrderflowEngine(delta_lookup=lambda *a: 0.3)
    e.ingest(P("x1", price=1.05))       # at near bid（卖）→ 记下异价
    e.ingest(P("x2", price=1.10))       # 中点、无挂单量 → tick up：d_strict=0，d_full=+1
    s = e.snapshot("SPY")
    assert s["counts"]["MID_TICK_UP"] == 1
    assert s["tide"]["ncp"] == pytest.approx(-1.05 * 10 * 100)          # 只有 x1 进 Tide
    assert s["hiro"]["call_shares"] == pytest.approx(-300 + 300)        # x1 −300，x2 +300


def test_tide_cap_otm_and_delta_weighted():
    e = OrderflowEngine(delta_lookup=lambda *a: 0.3 if a[3] > 700 else 0.7)
    e.ingest(P("big", price=50.0, bid=49, ask=50, size=1000, strike=710))  # 50·1000·100 = 5M → 封顶 2M，OTM
    e.ingest(P("itm", price=2.0, bid=1.9, ask=2.0, size=10, strike=690))    # ITM（|Δ|=0.7）
    t = e.snapshot("SPY")["tide"]
    assert t["ncp"] == pytest.approx(TIDE_CAP_USD + 2000)
    assert t["otm_only"]["ncp"] == pytest.approx(TIDE_CAP_USD)
    assert t["delta_weighted_prem"] == pytest.approx(5e6 * 0.3 + 2000 * 0.7)  # Δ 加权用未封顶金额（图 280）


def test_exemptions_and_revision():
    e = OrderflowEngine(delta_lookup=lambda *a: 0.5)
    e.ingest(P("s", stock_leg=True))
    e.ingest(P("m", multi_leg=True))
    e.ingest(P("n", ts=datetime(2026, 12, 10, 17, 0, tzinfo=ET)))
    c = e.snapshot("SPY")["counts"]
    assert c["exempt_stock_leg"] == 1 and c["exempt_multi_leg"] == 1 and c["exempt_non_rth"] == 1
    assert e.snapshot("SPY")["hiro"]["total_shares"] == 0
    e.ingest(P("r", size=10))
    e.ingest(P("r", size=30))  # 上游修订同一聚合单：不重复计数
    assert e.snapshot("SPY")["hiro"]["call_shares"] == pytest.approx(30 * 100 * 0.5)


def test_delta_chain_first_then_bsm():
    e = OrderflowEngine(delta_lookup=lambda *a: None)
    e.ingest(P("b1"))
    assert e.snapshot("SPY")["counts"]["delta_bsm"] == 1
    e2 = OrderflowEngine(delta_lookup=lambda *a: 0.42)
    e2.ingest(P("c1"))
    assert e2.snapshot("SPY")["counts"]["delta_chain"] == 1
    e3 = OrderflowEngine()
    e3.ingest(P("n1", iv=None))
    assert e3.snapshot("SPY")["counts"]["delta_none"] == 1


def test_windows_and_series():
    e = OrderflowEngine(delta_lookup=lambda *a: 0.5)
    for i, m in enumerate([0, 3, 10, 20]):
        e.ingest(P(f"w{i}", ts=datetime(2026, 12, 10, 14, m, 10, tzinfo=ET)))
    s = e.snapshot("SPY")
    unit = 10 * 100 * 0.5 * 700
    assert [p["hiro_usd"] for p in s["series"]] == pytest.approx([unit, 2 * unit, 3 * unit, 4 * unit])
    assert s["hiro"]["windows_usd"]["5m"] == pytest.approx(unit)       # 14:21 − 14:16 之间只有 14:20 一笔
    assert s["hiro"]["windows_usd"]["15m"] == pytest.approx(2 * unit)
    assert s["hiro"]["windows_usd"]["60m"] == pytest.approx(4 * unit)


def test_print_from_nightwatch_row():
    raw = ('{"aggregate_id":"a1","kind":"order","occurred_at":"2026-12-10T19:30:09.433Z","ticker":"SPXW",'
           '"contract_symbol":"O:SPXW261210C07000000","expiration":"2026-12-10","right":"C","contracts":3,'
           '"avg_fill_usd":2.08,"nbbo_bid_usd":2.04,"nbbo_ask_usd":2.24,"underlying_price_usd":7000.5,'
           '"min_iv_pct":0.2,"max_iv_pct":0.2,"min_strike_usd":7000,"contains_stock_leg":false,"leg_count":0}')
    p = print_from_nightwatch({"raw": raw, "aggregate_id": "a1", "strike": 7000.0})
    assert p.ticker == "SPX" and p.is_call and p.iv == 0.2 and p.spot == 7000.5 and p.size == 3
    assert print_from_nightwatch({"aggregate_id": "x"}) is None


def test_real_flow_sample_replay():
    """真实 12-10 SPY flow_events 前 20,000 行（只读）：能跑通、分类覆盖、HIRO 按分钟平滑推进。"""
    import glob
    import pyarrow.parquet as pq
    files = glob.glob(str(REAL_DATA / "lake/session_date_et=2026-12-10/symbol=SPY/dataset=flow_events/*.parquet"))
    if not files:
        pytest.skip("正式 lake 缺 12-10 SPY flow_events")
    pf = pq.ParquetFile(files[0])
    rows = []
    for b in pf.iter_batches(batch_size=50000, columns=["aggregate_id", "strike", "occurred_at", "raw"]):
        rows += [r for r in b.to_pylist() if "T14:30" <= r["occurred_at"][10:16] <= "T20:59"]
        if len(rows) >= 20000:
            break
    rows = rows[:20000]
    e = OrderflowEngine(r=0.04, q=0.012)
    n = 0
    for r in rows:
        p = print_from_nightwatch(r)
        if p:
            e.ingest(p)
            n += 1
    s = e.snapshot("SPY")
    assert n > 15000 and s["status"] == "ok"
    assert s["counts"].get("delta_bsm", 0) > 0
    assert sum(v for k, v in s["counts"].items() if k.startswith(("AT_", "ABOVE", "BELOW", "INSIDE"))) > 1000
    assert len(s["series"]) >= 2  # 12-10 RTH 极密：2 万行约 3 分钟


# ---------------- HIRO 四象限 / 分钟 OHLC / 口径开关 ----------------
def test_hiro_four_quadrants_exact():
    """客户买 Call +、卖 Call −、买 Put −、卖 Put +；h_$ = d·Q·100·Δ·S。"""
    e = OrderflowEngine(delta_lookup=lambda *a: 0.5 if a[2] else -0.4)
    cases = [("bc", True, 1.2, +1), ("sc", True, 1.0, -1), ("bp", False, 1.2, -1), ("sp", False, 1.0, +1)]
    for i, (uid, call, px, sign) in enumerate(cases):
        e2 = OrderflowEngine(delta_lookup=lambda *a: 0.5 if a[2] else -0.4)
        e2.ingest(P(uid, call=call, price=px, strike=700 + i))
        d = 0.5 if call else -0.4
        assert e2.snapshot("SPY")["hiro"]["total_usd"] == pytest.approx(sign * 10 * 100 * abs(d) * 700)
        e.ingest(P(uid, call=call, price=px, strike=700 + i))
    assert e.snapshot("SPY")["hiro"]["total_usd"] == pytest.approx(0.0)


def test_hiro_ohlc_and_variants():
    from datetime import timedelta
    e = OrderflowEngine(delta_lookup=lambda *a: 0.5 if a[2] else -0.5)
    e.ingest(P("a", call=True, price=1.2, size=10))                           # +350000
    e.ingest(P("b", call=False, price=1.2, size=30, ts=T0 + timedelta(seconds=5)))  # −1050000
    e.ingest(P("c", call=True, price=1.2, size=20, ts=T0 + timedelta(seconds=10)))  # +700000
    e.ingest(P("d", call=True, price=1.2, size=10, ts=T0 + timedelta(minutes=1), exp=date(2026, 12, 18)))  # 非 0DTE
    e.ingest(P("m", call=True, price=1.2, size=10, ts=T0 + timedelta(minutes=1), multi_leg=True))  # 多腿
    v = e.hiro_ohlc("SPY", mode="put_call")
    b0, b1 = v["series"]
    assert (b0["o"], b0["h"], b0["l"], b0["c"]) == pytest.approx((0, 350000, -700000, 0))
    assert b0["call"]["c"] == pytest.approx(1050000) and b0["put"]["c"] == pytest.approx(-1050000)
    assert b1["o"] == pytest.approx(0) and b1["c"] == pytest.approx(350000)              # 默认剔除多腿
    assert e.hiro_ohlc("SPY", all_trades=True)["series"][-1]["c"] == pytest.approx(700000)
    assert e.hiro_ohlc("SPY", next_expiry=True)["series"][-1]["c"] == pytest.approx(0)   # 只 0DTE
    snap = e.snapshot("SPY")
    assert snap["hiro"]["total_usd"] == pytest.approx(350000)                           # 规格默认累计不含多腿
    assert set(snap["hiro_ohlc"]) == {"all:any", "all:next", "single:any", "single:next"}


def test_hiro_view_four_lines():
    from datetime import timedelta
    from app.engine.hiro_view import hiro_view
    e = OrderflowEngine(delta_lookup=lambda *a: 0.5 if a[2] else -0.5)
    e.ingest(P("a", call=True, price=1.2, size=10))                                   # 0DTE call +350000
    e.ingest(P("b", call=False, price=1.2, size=10, ts=T0 + timedelta(seconds=5),
               exp=date(2026, 12, 18)))                                               # 非 0DTE put −350000
    v = hiro_view(e.snapshot("SPY"), True, "put_call", False, True)
    L = v["hiro_lines"]
    assert set(L) == {"calls_all", "puts_all", "calls_next_expiry", "puts_next_expiry", "total_all", "total_next_expiry"}
    assert L["calls_all"]["last_usd"] == pytest.approx(350000) and L["puts_all"]["last_usd"] == pytest.approx(-350000)
    assert L["calls_next_expiry"]["last_usd"] == pytest.approx(350000)
    assert L["puts_next_expiry"]["last_usd"] == pytest.approx(0)
    assert L["total_all"]["last_usd"] == pytest.approx(0)
    assert "hiro_ohlc" not in v


def test_aggregate_iv_range_uses_midpoint_not_dropped():
    r = {"aggregate_id": "x", "kind": "order", "occurred_at": "2026-12-10T15:00:00Z", "ticker": "SPY",
         "contract_symbol": "O:X", "expiration": "2026-12-18", "right": "C", "strike": 700, "contracts": 5,
         "avg_fill_usd": 2.0, "nbbo_bid_usd": 1.0, "nbbo_ask_usd": 2.0, "underlying_price_usd": 700.0}
    assert print_from_nightwatch({**r, "min_iv_pct": 0.18, "max_iv_pct": 0.20}).iv == pytest.approx(0.19)
    assert print_from_nightwatch({**r, "min_iv_pct": None, "max_iv_pct": None}).iv is None
    e = OrderflowEngine()
    e.ingest(print_from_nightwatch({**r, "min_iv_pct": 0.18, "max_iv_pct": 0.20}))
    assert e.snapshot("SPY")["hiro"]["total_usd"] > 0


def test_live_gap_detection_and_restart_gap(caplog):
    """盘中 ≥3 分钟无成交 → 记为断档（区分重启空窗 / 上游断流）；短间隔与盘外不记。"""
    from datetime import datetime
    from app.services.orderflow_service import OrderflowService
    from app.timeutil import ET
    svc = OrderflowService.__new__(OrderflowService)
    svc.gaps, svc._live_last, svc._boot_last = [], None, datetime(2026, 12, 15, 9, 57, tzinfo=ET)
    svc._note_live(datetime(2026, 12, 15, 10, 43, 5, tzinfo=ET))          # 重启空窗 46 分钟
    svc._note_live(datetime(2026, 12, 15, 10, 44, tzinfo=ET))             # 正常
    svc._note_live(datetime(2026, 12, 15, 11, 58, tzinfo=ET))             # 上游断流 74 分钟
    svc._note_live(datetime(2026, 12, 15, 16, 30, tzinfo=ET))             # 盘后：不记
    assert [(g["kind"], g["secs"] // 60) for g in svc.gaps] == [("restart", 46), ("stream", 74)]
