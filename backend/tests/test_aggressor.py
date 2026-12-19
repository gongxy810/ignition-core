"""规格 2.1：主动方向推断引擎（清洗三规则 + 四级分类双轨）与 Time & Sales 接口 / 推送。
临时目录副本 + 随机端口，0 units，不碰 data/。"""
from __future__ import annotations

import asyncio
import json
import random
import sqlite3
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import uvicorn
from websockets.asyncio.client import connect

from app.engine.aggressor import (GUARD_US, AggressorEngine, NbboRing, Quote, Trade, classify, label_of, merge_shards,
                                  stats_view, tape_row)
from app.engine.orderflow import classify_option_tick, print_from_nightwatch
from app.main import create_app
from app.services.tape_service import _Book
from app.timeutil import ET

C = "SPY261218C00700000"
T = 1_000_000_000


def q(ts, bid=1.0, ask=1.2, bs=10, as_=10):
    return Quote(ts, bid, ask, bs, as_)


def one(price, quote, *, cond=None, seed=None):
    e = AggressorEngine()
    trades = []
    if seed is not None:  # 先成交一笔不同价，作 Tick Test 前值
        trades.append(Trade(C, T, seed, 1, "X", None))
    trades.append(Trade(C, T + 10_000, price, 1, "X", cond))
    return e.process([(C, quote)], trades)[-1]


# ---------------- 规则 1：后向 As-Of ----------------
def test_asof_guard_boundary_never_looks_ahead():
    r = NbboRing()
    r.push(q(T - 10_000, 1.0, 1.1))
    r.push(q(T - GUARD_US, 2.0, 2.1))      # 恰好等于 τ_k − 500 µs：可用
    r.push(q(T - GUARD_US + 1, 3.0, 3.1))  # 晚 1 µs：受保护偏置屏蔽
    r.push(q(T + 1, 4.0, 4.1))
    assert r.asof(T).bid == 2.0
    assert r.asof(T, 0).bid == 3.0
    assert r.asof(T - 10_000 + GUARD_US - 1) is None


def test_asof_out_of_order_quotes_and_bounded_ring():
    r = NbboRing(maxlen=8)
    r.push(q(T, 1.0))
    r.push(q(T - 5_000, 0.9))              # 乱序到达
    assert r.asof(T).bid == 0.9
    for i in range(200):
        r.push(q(T + i * 1000, 1.0 + i * 0.0001))
    assert len(r) <= 8 + 8 // 4 + 1
    assert r.asof(T + 199_000 + GUARD_US).ts_us == T + 199_000


def test_post_trade_quote_jump_does_not_pollute():
    """成交扫掉卖一后盘口在 200 µs 内上跳：必须仍按跳变前报价判为主动买。"""
    e = AggressorEngine()
    out = e.process([(C, q(T - 2_000, 1.0, 1.2)), (C, q(T - 200, 1.2, 1.4))], [Trade(C, T, 1.2, 5, "X")])
    assert (out[0].d_strict, out[0].exec_tag, out[0].quote.ask) == (1, "AT_NEAR_ASK", 1.2)


# ---------------- 规则 2：锁盘 / 穿盘 / 离群 ----------------
def test_locked_crossed_quotes_dropped_latest_valid_used():
    r = NbboRing()
    assert r.push(q(T - 9_000, 1.0, 1.2))
    assert not r.push(q(T - 8_000, 1.2, 1.2))
    assert not r.push(q(T - 7_000, 1.3, 1.2))
    assert not r.push(q(T - 6_000, float("nan"), 1.2))
    assert r.rejected == 3 and r.asof(T).ask == 1.2 and r.asof(T).bid == 1.0
    assert classify(1.2, 1.2, 1.2) == (None, None, "INVALID_QUOTE")


def test_outlier_bounds_and_iso_exemption():
    # 合理区间 [0.8, 1.4]
    assert classify(1.41, 1.0, 1.2) == (None, None, "OUTLIER")
    assert classify(0.79, 1.0, 1.2) == (None, None, "OUTLIER")
    assert classify(1.39, 1.0, 1.2) == (1, 1, "ABOVE_ASK")
    assert classify(0.81, 1.0, 1.2) == (-1, -1, "BELOW_BID")
    assert one(1.6, q(T), cond="S").exec_tag == "ABOVE_ASK"   # ISO 放行
    assert one(0.5, q(T), cond="S").d_full == -1
    assert one(1.6, q(T), cond="I").d_full is None


def test_rejected_trade_does_not_feed_tick_test():
    e = AggressorEngine()
    e.process([(C, q(T, 1.0, 1.2))], [Trade(C, T + 1_000, 5.0, 1, "X")])          # 离群
    out = e.process([], [Trade(C, T + 2_000, 1.1, 1, "X")])
    assert out[0].exec_tag == "MID_UNCLASSIFIED" and (out[0].d_strict, out[0].d_full) == (0, 0)


def test_no_quote_and_bad_numbers_have_no_direction():
    e = AggressorEngine()
    assert e.process([], [Trade(C, T, 1.0, 1, "X")])[0].exec_tag == "NO_QUOTE"
    for bad in (None, float("nan"), float("inf"), 0.0, -1.0):
        assert classify(bad, 1.0, 1.2) == (None, None, "BAD_TRADE")
    assert classify(1.1, 1.0, 1.2, None, 50, 1.0)[2] == "MID_TICK_UP"             # 挂单量缺一侧 → 不算失衡度


# ---------------- 规则 3：分片合并 ----------------
def test_shard_merge_key():
    a, b = q(T - 9_000), q(T - 5_000)
    t = lambda sz, px=1.2, ex="X", cd="I", ts=T: Trade(C, ts, px, sz, ex, cd)  # noqa: E731
    m = merge_shards([(t(3), a), (t(4, ts=T - 2), a), (t(5, ex="C"), a), (t(6, px=1.15), a), (t(7, cd="S"), a), (t(8), b),
                      (t(1), None), (t(1), None)])
    assert [(x[0].size, x[2]) for x in m] == [(7, 2), (5, 1), (6, 1), (7, 1), (8, 1), (1, 1), (1, 1)]
    assert m[0][0].ts_us == T - 2


def test_merge_before_classify():
    e = AggressorEngine()
    out = e.process([(C, q(T))], [Trade(C, T + 1_000 + i, 1.2, 10, "X", "I") for i in range(5)])
    assert len(out) == 1 and out[0].trade.size == 50 and out[0].shards == 5 and e.counts == {"AT_NEAR_ASK": 1}


# ---------------- 四级分类 ----------------
def test_zero_bid():
    assert classify(0.05, 0.0, 0.05) == (1, 1, "AT_ASK_ZERO_BID")
    assert classify(0.03, 0.0, 0.05, None, None, 0.02) == (0, 1, "SUB_ASK_ZERO_BID")
    assert classify(0.03, 0.0, 0.05, None, None, 0.04) == (0, -1, "SUB_ASK_ZERO_BID")
    assert classify(0.03, 0.0, 0.05) == (0, 0, "SUB_ASK_ZERO_BID")


@pytest.mark.parametrize("price,exp", [
    (11.5, (1, 1, "ABOVE_ASK")), (11.0, (1, 1, "AT_NEAR_ASK")), (10.70, (1, 1, "AT_NEAR_ASK")),
    (10.69, (1, 1, "INSIDE_BUY")), (10.51, (1, 1, "INSIDE_BUY")), (10.49, (-1, -1, "INSIDE_SELL")),
    (10.31, (-1, -1, "INSIDE_SELL")), (10.30, (-1, -1, "AT_NEAR_BID")), (10.0, (-1, -1, "AT_NEAR_BID")),
    (9.5, (-1, -1, "BELOW_BID"))])
def test_clnv_bands(price, exp):
    assert classify(price, 10.0, 11.0) == exp


@pytest.mark.parametrize("bs,as_,last,exp", [
    (80, 20, 1.0, (0, -1, "MID_MICRO_SELL")), (20, 80, 2.0, (0, 1, "MID_MICRO_BUY")),
    (79, 21, 10.0, (0, 1, "MID_TICK_UP")), (50, 50, 11.0, (0, -1, "MID_TICK_DOWN")),
    (50, 50, None, (0, 0, "MID_UNCLASSIFIED")), (0, 0, 10.0, (0, 1, "MID_TICK_UP"))])
def test_midpoint_micro_then_tick(bs, as_, last, exp):
    assert classify(10.5, 10.0, 11.0, bs, as_, last) == exp


def test_tick_uses_last_different_price_and_dual_track():
    e = AggressorEngine()
    qs = [(C, q(T, 1.0, 1.2))]
    # 1.00 → 1.10（中点，上行）→ 1.10（同价：仍对比 1.00）
    out = e.process(qs, [Trade(C, T + 1_000 * i, p, 1, f"E{i}") for i, p in enumerate((1.0, 1.1, 1.1), 1)])
    assert [(c.d_strict, c.d_full, c.exec_tag) for c in out] == [(-1, -1, "AT_NEAR_BID"), (0, 1, "MID_TICK_UP"),
                                                               (0, 1, "MID_TICK_UP")]


def test_complex_book_flag():
    assert one(1.2, q(T), cond="f").complex_leg and not one(1.2, q(T), cond="I").complex_leg


def test_guarded_wrapper_equals_spec_code():
    rnd = random.Random(7)
    for _ in range(5000):
        b = round(rnd.choice([0.0, rnd.uniform(0.01, 5)]), 2)
        a = round(b + rnd.choice([-0.01, 0, 0.01, 0.02, 0.1, 0.5]), 2)
        p = round(max(0.01, rnd.uniform(b - 0.3, a + 0.3)), 2)
        args = (p, b, a, rnd.randint(0, 50), rnd.randint(0, 50), rnd.choice([None, p, p + 0.05, p - 0.05]))
        want, got = classify_option_tick(*args), classify(*args)
        assert got[2] == want[2]
        assert got == want if want[2] not in ("INVALID_QUOTE", "OUTLIER") else got[:2] == (None, None)


# ---------------- 夜航社聚合单 → 逐笔簿 ----------------
def _row(i, price, *, bid=1.0, ask=1.2, size=10, strike=700, right="C", day=datetime(2026, 12, 10, 15, 0, tzinfo=timezone.utc), **kw):
    return {"aggregate_id": f"a{i}", "kind": "order", "leg_count": 0, "ticker": "SPY", "expiration": "2026-12-18",
            "contract_symbol": f"O:SPY261218{right}{strike:05d}000", "right": right, "min_strike_usd": strike,
            "occurred_at": (day + timedelta(milliseconds=137 * i)).isoformat(), "avg_fill_usd": price, "contracts": size,
            "nbbo_bid_usd": bid, "nbbo_ask_usd": ask, "underlying_price_usd": 700.0, "min_iv_pct": 0.18,
            "max_iv_pct": 0.18, **kw}


def test_book_time_sales_order_contract_stats_and_revision():
    bk = _Book("SPY", "2026-12-10", False)
    for r in (_row(1, 1.2), _row(3, 0.9), _row(2, 1.1), _row(4, 1.2, strike=705), _row(5, 1.2, kind="strategy", leg_count=2),
              _row(6, 1.1, bid=None, ask=None)):
        bk.add(r)
    rows, st = bk.time_sales(None, 10, 0)
    assert [x[0].uid for x in rows] == ["a6", "a5", "a4", "a3", "a2", "a1"]       # 按成交时间倒序，不按到达顺序
    v = stats_view(st)
    assert v["strict"]["buy"]["n"] == 2 and v["strict"]["sell"]["n"] == 1 and v["strict"]["mid"]["n"] == 1
    assert v["excluded"]["n"] == 2 and v["by_tag"]["MULTI_LEG"]["n"] == 1 and v["by_tag"]["NO_QUOTE"]["n"] == 1
    assert v["full"]["buy"]["n"] == 3                                             # 中点成交：full 有方向，strict 没有
    rows, st = bk.time_sales("SPY261218C00705000", 10, 0)
    assert [x[0].uid for x in rows] == ["a4"] and stats_view(st)["total"]["n"] == 1
    seq = bk.seq
    bk.add(_row(1, 1.0, size=20))                                                # 同 aggregate_id 修订
    rows, st = bk.time_sales(None, 10, 0)
    assert len(rows) == 6 and stats_view(st)["total"]["n"] == 6 and stats_view(st)["strict"]["sell"]["n"] == 2
    got, s2, sk = bk.since(seq, 100)
    assert [x[0].uid for x in got] == ["a1"] and s2 == seq + 1 and sk == 0
    got, _, sk = bk.since(0, 2)
    assert len(got) == 2 and sk == s2 - 2


def test_tape_row_never_invents_missing_fields():
    r = tape_row(print_from_nightwatch(_row(1, 1.2)), 1, "AT_NEAR_ASK", 9)
    assert r["label"] == "BUY" and r["ts"] % 1000 == 137 and r["prem"] == pytest.approx(1200)
    assert r["cond"] is None and r["exch"] is None
    m = tape_row(print_from_nightwatch(_row(2, 1.2, kind="strategy", leg_count=2)), 1, "AT_NEAR_ASK", 9)
    assert m["multi_leg"] and m["label"] is None and m["d_strict"] is None and m["d_full"] is None
    assert label_of("MID_TICK_UP") == "MID" and label_of("OUTLIER") is None


# ---------------- 接口与推送 ----------------
async def test_endpoint_and_ws_push(settings):
    now = datetime.now(ET)
    con = sqlite3.connect(settings.sqlite_path)
    con.execute("CREATE TABLE IF NOT EXISTS flow_live (aggregate_id TEXT PRIMARY KEY, session_date TEXT NOT NULL, "
                "ticker TEXT NOT NULL, occurred_at TEXT NOT NULL, payload TEXT NOT NULL)")
    today = now.date().isoformat()

    def put(rows):
        con.executemany("INSERT OR REPLACE INTO flow_live(aggregate_id,session_date,ticker,occurred_at,payload) VALUES(?,?,?,?,?)",
                        [(r["aggregate_id"], today, "SPY", r["occurred_at"], json.dumps(r)) for r in rows])
        con.commit()
    put([_row(1, 1.2, day=now), _row(2, 0.9, day=now)])
    app = create_app(settings, start_sources=False, analytics_loop=False, scanner_loop=False)
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="on"))
    task = asyncio.create_task(srv.serve())
    while not srv.started:
        await asyncio.sleep(0.02)
    port = srv.servers[0].sockets[0].getsockname()[1]
    assert port not in (8765, 8766)
    app.state.replay.live_day = today  # 模拟已切到实盘
    try:
        async with await asyncio.to_thread(httpx.AsyncClient, base_url=f"http://127.0.0.1:{port}", timeout=60) as c:
            d = (await c.get("/api/orderflow/tape", params={"ticker": "SPY"})).json()
            for _ in range(50):
                if d["status"] == "ok":
                    break
                await asyncio.sleep(0.1)
                d = (await c.get("/api/orderflow/tape", params={"ticker": "SPY"})).json()
            assert [r["uid"] for r in d["rows"]] == ["a2", "a1"] and d["stats"]["total"]["n"] == 2
            assert d["caps"]["condition"] is False and d["replay"] is None
            one_c = (await c.get("/api/orderflow/tape", params={"ticker": "SPY", "contract": "o:spy261218c00700000"})).json()
            assert len(one_c["rows"]) == 2
            assert (await c.get("/api/orderflow/tape", params={"ticker": "NOPE"})).status_code == 404
            async with connect(f"ws://127.0.0.1:{port}/ws") as ws:
                await ws.send(json.dumps({"op": "subscribe", "topics": ["tape:SPY"]}))
                assert json.loads(await ws.recv())["type"] == "subscribed"
                for _ in range(100):
                    if "SPY" in app.state.time_sales._seen:
                        break
                    await asyncio.sleep(0.02)
                put([_row(3, 1.1, day=now), _row(4, 1.2, right="P", day=now)])
                msg = json.loads(await asyncio.wait_for(ws.recv(), 5))
                it = msg["items"][0]
                assert it["type"] == "tape" and it["ticker"] == "SPY"
                assert [r["uid"] for r in it["rows"]] == ["a3", "a4"] and it["rows"][0]["exec_tag"] == "MID_TICK_UP"
            # publish_threadsafe 在工作线程更新统计之前入队；收到两行之后仍可能抢先读到上一拍健康状态。
            for _ in range(50):
                h = (await c.get("/api/health")).json()
                if h["time_sales"]["pushed_rows"] >= 2:
                    break
                await asyncio.sleep(.02)
            assert h["time_sales"]["pushed_rows"] == 2 and h["nightwatch_units"]["used"] == 0
            assert (await c.get("/api/feed", params={"ticker": "SPY"})).json()["rows"][0]["uid"] == "a4"
    finally:
        con.close()
        srv.should_exit = True
        await task
