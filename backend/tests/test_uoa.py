"""规格 2.2：Sweep / Split / Block、SEC DERA 三阶段、策略分类树、开平仓概率、缺字段降级与接口推送。
临时目录副本 + 随机端口，0 units，不碰 data/。"""
from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import date, datetime, timedelta, timezone

import httpx
import numpy as np
import pytest
import uvicorn
from websockets.asyncio.client import connect

from app.engine.uoa import (MS, OTHER, UNPAIRED, FlowTrade, UoaEngine, classify_strategy, exec_type, infer_open_close_probability,
                            merge_legs, minute_of_day, ms_clusters, peck, resolve, upstream_strategy_card)
from app.main import create_app
from app.timeutil import ET

T0 = int(datetime(2026, 12, 10, 15, 0, tzinfo=timezone.utc).timestamp()) * 1_000_000_000  # 10:00 ET
E1, E2 = date(2026, 12, 18), date(2027, 1, 15)
_n = iter(range(10 ** 9))


def tr(ms=0.0, k=700, call=True, d=1, size=10, price=2.0, cond=None, exch="X", exp=E1, uid=None, **kw):
    return FlowTrade(uid=uid or f"t{next(_n)}", root="SPY", contract=f"SPY{exp:%y%m%d}{'C' if call else 'P'}{k}", expiry=exp, strike=k,
                     is_call=call, price=price, size=size, ts_ns=T0 + int(ms * MS), d_full=d, exch=exch, cond=cond,
                     **{"delta": 0.5 if call else -0.5, "oi_t1": 1000.0, "prior_vol": 0.0, **kw})


def run(trades, **kw):
    e = UoaEngine(min_prem=kw.pop("min_prem", 0.0), **kw)
    for t in trades:
        e.add(t)
    e.flush()
    return sorted(e.cards.values(), key=lambda c: (c["ts"], c["id"]))


# ---------------- 单腿执行类型 ----------------
def test_iso_sweep_split_block():
    assert exec_type([tr(cond="S", size=1)])[0] == "ISO_SWEEP"
    assert exec_type([tr(cond="b")])[0] == exec_type([tr(cond="d")])[0] == "ISO_SWEEP"
    two = lambda a, b, sz=63: [tr(size=sz, exch=a), tr(1, size=sz, exch=b)]  # noqa: E731  2×63×200 = 25,200
    assert exec_type(two("X", "C"))[:3] == ("ISO_SWEEP", 2, 2)
    assert exec_type(two("X", "X"))[:3] == ("SPLIT", 2, 1)
    assert exec_type(two("X", "C", 62))[0] is None                         # 24,800 < 25,000
    assert exec_type([tr(size=150, price=3.4)])[0] == "BLOCK"               # 51,000
    assert exec_type([tr(size=149, price=9)])[0] is None
    assert exec_type([tr(size=150, price=3.3)])[0] is None
    assert exec_type([tr(size=1, cond="c")])[0] == exec_type([tr(size=1, cond="e")])[0] == "BLOCK"


def test_missing_exchange_never_fakes_count():
    ts = [tr(size=100, exch=None), tr(1, size=100, exch="C")]
    typ, n, ecnt, note = exec_type(ts)
    assert (typ, n, ecnt) == ("MULTI_FILL", 2, None) and "无法区分" in note
    typ, n, ecnt, note = exec_type([tr(size=100, exch=None, fills=3, sweep_flag=True)])
    assert (typ, n, ecnt) == ("ISO_SWEEP", 3, None) and "上游扫单标记" in note
    assert exec_type([tr(size=200, price=5, exch=None, fills=1, sweep_flag=False)])[0] == "BLOCK"   # 大宗不依赖交易所


def test_50ms_window_and_grouping():
    a = [tr(0, size=70, exch="X"), tr(50, size=70, exch="C")]
    assert [c["type"] for c in run(a)] == ["ISO_SWEEP"]
    assert run([tr(0, size=70, exch="X"), tr(50.001, size=70, exch="C")]) == []      # 超窗，各自不成立
    assert run([tr(0, size=70, exch="X"), tr(1, size=70, exch="C", d=-1)]) == []     # 方向不同不合并


def test_window_closes_only_after_watermark():
    e = UoaEngine(min_prem=0)
    e.add(tr(0, size=70, exch="X"))
    assert e.step(T0 + 50 * MS) == ([], [])
    e.add(tr(30, size=70, exch="C"))
    new, gone = e.step(T0 + 51 * MS)
    assert [c["fills"] for c in new] == [2] and gone == []


# ---------------- SEC DERA 三阶段 ----------------
def test_step1_thresholds():
    c = lambda *ms: [len(x) for x in ms_clusters([tr(m) for m in ms], 3 * MS, 2 * MS)]  # noqa: E731
    assert c(0, 2, 3) == [3]
    assert c(0, 2.001) == [1, 1]          # 相邻 > 2 ms
    assert c(0, 1.5, 3.001) == [2, 1]     # 总跨度 > 3 ms


def test_step1_keys_exchange_and_condition():
    v = [tr(0, 700, d=1, cond="f"), tr(1, 705, d=-1, cond="f")]
    assert [x["type"] for x in run(v)] == ["VERTICAL_SPREAD"]
    for other in ({"exch": "C"}, {"cond": "g"}):
        kw = {"cond": "f", **other}
        assert {x["type"] for x in run([tr(0, 700, d=1, cond="f"), tr(1, 705, d=-1, **kw)])} == {UNPAIRED}


def ic(ms=0.0, size=10, base=700, cond="f"):
    return [tr(ms, base - 10, False, 1, size, cond=cond), tr(ms, base - 5, False, -1, size, cond=cond),
            tr(ms, base + 5, True, -1, size, cond=cond), tr(ms, base + 10, True, 1, size, cond=cond)]


def test_step21_splits_collided_packages():
    """两个包裹相隔 1.5 ms 落进同一个 3 ms 簇，张数 10 与 100（比值 ≥ 3）→ 1 ms 窗口拆开。"""
    o, r = resolve(ic(0, 10) + [tr(1.5, 720, d=1, size=100, cond="f"), tr(1.5, 730, d=-1, size=100, cond="f")])
    assert [x[0] for x in o] == ["IRON_CONDOR", "VERTICAL_SPREAD"] and r == []


def test_ratio_gate():
    """≥4 腿、张数比 < 3：视为同一订单，不拆。"""
    legs = [tr(0, 700 + i, d=1 if i % 2 else -1, size=10 + i, cond="f") for i in range(5)]
    o, r = resolve(legs)
    assert [(x[0], len(x[1])) for x in o] == [(OTHER, 5)] and r == []


def test_step22_pecking_order():
    """同一毫秒里混着铁鹰、垂直、跨式和一条孤腿：按优先级配对，孤腿留给 Step 3。"""
    mix = ic(0, 10) + [tr(0, 720, d=1, size=40, cond="f"), tr(0, 730, d=-1, size=40, cond="f"),
                       tr(0, 740, True, 1, 60, cond="f"), tr(0, 740, False, 1, 60, cond="f"), tr(0, 750, d=1, size=7, cond="f")]
    o, r = resolve(mix)
    assert [x[0] for x in o] == ["IRON_CONDOR", "VERTICAL_SPREAD", "STRADDLE"] and [t.strike for t in r] == [750]
    o, left = peck(merge_legs(ic(0, 10)))                    # 铁鹰优先于两个垂直
    assert [x[0] for x in o] == ["IRON_CONDOR"] and left == []


def test_step3_retracts_orphans_and_bounds():
    e = UoaEngine(min_prem=0)
    e.add(tr(0, 700, d=1, cond="f", uid="a"))
    new, _ = e.step(T0 + 100 * MS)
    assert [c["type"] for c in new] == [UNPAIRED]
    e.add(tr(2900, 705, d=-1, cond="f", uid="b"))
    e.step(T0 + 3000 * MS)
    assert e.step3(T0 + 3500 * MS) == ([], [])                # 宽窗未关闭
    new, gone = e.step3(T0 + 6000 * MS)
    assert [c["type"] for c in new] == ["VERTICAL_SPREAD"] and sorted(gone) == ["SPY:a", "SPY:b"]
    assert e.counts[UNPAIRED] == 0 and len(e.cards) == 1
    assert [c["type"] for c in run([tr(0, 700, d=1, cond="f"), tr(3001, 705, d=-1, cond="f")])] == [UNPAIRED] * 2
    far = run([tr(0, 700, d=1, cond="f"), tr(2500, 705, d=-1, cond="f"), tr(5001, 710, d=1, cond="f")])  # 总跨度 > 5 s
    assert [c["type"] for c in far] == ["VERTICAL_SPREAD", UNPAIRED]


# ---------------- 分类树 ----------------
def cls(*t):
    return classify_strategy(merge_legs(t))


def test_strategy_tree():
    assert cls(*ic()) == "IRON_CONDOR"
    bad = ic()
    assert cls(*bad[:3], tr(0, 710, True, 1, 11)) is None                                   # 不等量
    assert cls(tr(k=700, size=5), tr(k=705, d=-1, size=10), tr(k=710, size=5)) == "BUTTERFLY"
    assert cls(tr(k=700, size=5), tr(k=705, d=-1, size=9), tr(k=710, size=5)) is None
    assert cls(tr(k=700), tr(k=705, d=-1)) == "VERTICAL_SPREAD"
    assert cls(tr(k=700), tr(k=705, d=-1, size=20)) == "RATIO_SPREAD"
    assert cls(tr(k=700), tr(k=705)) is None                                                # 同向不是价差
    assert cls(tr(k=700, d=-1), tr(k=700, exp=E2)) == "CALENDAR_ROLL"
    assert cls(tr(k=700, d=-1), tr(k=710, exp=E2)) == "DIAGONAL_ROLL"
    assert cls(tr(k=700), tr(k=700, call=False)) == "STRADDLE"
    assert cls(tr(k=705), tr(k=695, call=False)) == "STRANGLE"
    assert cls(tr(k=705), tr(k=695, call=False, d=-1)) == "RISK_REVERSAL"
    assert cls(tr(k=700), tr(k=700, call=False, d=-1)) == "SYNTHETIC"
    assert cls(tr(k=700, d=0), tr(k=705, d=-1)) is None and cls(tr(k=700, d=None), tr(k=705)) is None


def test_stock_contingent_and_bias():
    c = run([tr(0, 700, d=1, cond="k", size=50)])[0]
    assert c["type"] == "STOCK_CONTINGENT" and c["bias"] is None and c["net_delta"] is None
    for x in "nopqrs":
        assert run([tr(cond=x)])[0]["type"] == "STOCK_CONTINGENT"
    assert run([tr(cond="t")])[0]["type"] == UNPAIRED
    v = run([tr(0, 700, d=1, cond="f", delta=0.6, price=5), tr(1, 705, d=-1, cond="f", delta=0.4, price=3)])[0]
    assert v["bias"] == "BULLISH" and v["net_delta"] == pytest.approx(200) and v["net_prem"] == pytest.approx(2000) and len(v["legs"]) == 2
    s = run([tr(0, 700, True, 1, cond="f", delta=0.5), tr(0, 700, False, 1, cond="f", delta=-0.5)])[0]
    assert s["type"] == "STRADDLE" and s["bias"] == "NEUTRAL"
    assert run([tr(size=200, price=5, call=False)])[0]["bias"] == "BEARISH"
    n = run([tr(size=200, price=5, delta=None)])[0]
    assert n["bias"] is None and n["open_close"]["missing"] == ["delta", "iv_pop"]


# ---------------- 开平仓概率 ----------------
def P(q=100, oi=1000, pv=0, ad=0.5, dte=4, mod=100, d=1, iv=0.0):
    return infer_open_close_probability(q, oi, pv, ad, dte, mod, d, iv)


def test_guaranteed_open():
    r = P(q=1000, oi=300, pv=100)
    assert r["p_open"] == pytest.approx(0.6 + 0.4 * 0.75) and r["guaranteed_open"] == 600 and r["label"] == "GUARANTEED_BTO"
    assert P(q=1000, oi=300, pv=100, d=-1)["label"] == "GUARANTEED_STO"
    assert P(q=400, oi=300, pv=100)["guaranteed_open"] == 0                  # 等于上限不算超出


def test_probability_terms():
    base = 0.5 + 0.2 * np.tanh(100 / 1050 - 1) + 0.05
    assert P()["p_open"] == pytest.approx(base)
    assert P(ad=0.39)["p_open"] == pytest.approx(base + 0.12)
    assert P(ad=0.76)["p_open"] == pytest.approx(base - 0.20)
    assert P(dte=7)["p_open"] == pytest.approx(base + 0.08)
    assert P(dte=1)["p_open"] == P(dte=2)["p_open"] == pytest.approx(base - 0.12)
    assert P(dte=0)["p_open"] == pytest.approx(base + 0.15) and P(dte=0, mod=120)["p_open"] == pytest.approx(base)
    assert P(mod=30)["p_open"] == P(mod=360)["p_open"] == pytest.approx(base - 0.15)
    assert P(iv=20.1)["p_open"] == pytest.approx(base + 0.10) and P(iv=20.0)["p_open"] == pytest.approx(base)
    assert P(d=-1, iv=30)["p_open"] == pytest.approx(base)


def test_0dte_closing_wave():
    assert P(pv=1000, dte=0, mod=329)["p_open"] - P(pv=1000, dte=0, mod=330)["p_open"] == pytest.approx(0.40)
    r = P(dte=0, mod=345)
    assert r["p_open"] < 0.35 and r["label"] == "EST_BTC" and r["likely"] == "BTC_LIKELY"
    assert P(dte=0, mod=345, d=-1)["likely"] == "STC_LIKELY"
    assert P(dte=1, mod=345)["p_open"] > r["p_open"]                         # 非 0DTE 不套用
    assert minute_of_day(int(datetime(2026, 12, 10, 15, 0, tzinfo=ET).timestamp()) * 10 ** 9) == 330


def test_eta_mapping_clip_and_guards():
    for r in (P(), P(dte=0, mod=345), P(q=9000)):
        assert r["eta"] == pytest.approx(2 * r["p_open"] - 1)
    hi = P(q=900, oi=100, pv=5000, ad=0.2, dte=0, mod=60, iv=50)
    assert hi["p_open"] == 0.98 and hi["label"] == "EST_BTO"
    assert P(q=1, oi=100000, ad=0.9, dte=0, mod=350)["p_open"] == 0.05
    assert P()["label"] == "MIXED_UNCERTAIN"
    assert P(oi=None) is None and P(pv=None) is None and P(q=0) is None and P(oi=float("nan")) is None
    assert P(d=0, q=5000)["label"] == "GUARANTEED_OPEN" and P(d=0, dte=0, mod=345)["label"] == "MIXED_UNCERTAIN"


# ---------------- 修订、门槛、上游组合单 ----------------
def test_revision_retracts_card():
    e = UoaEngine(min_prem=25_000)
    e.add(tr(0, size=200, price=5, uid="a"))
    assert len(e.step(T0 + 1000 * MS)[0]) == 1
    e.add(tr(0, size=20, price=5, uid="a"))
    assert e.step(T0 + 2000 * MS) == ([], ["SPY:a"]) and not e.cards and e.counts["BLOCK"] == 0


def test_small_clusters_counted_not_shown():
    e = UoaEngine(min_prem=25_000)
    e.add(tr(cond="S", size=1))
    assert e.flush() == ([], []) and e.counts["ISO_SWEEP"] == 1


def test_upstream_strategy_row():
    r = {"aggregate_id": "g1", "kind": "strategy", "leg_count": 2, "ticker": "SPXW", "occurred_at": "2026-12-10T15:00:00.123Z",
         "strategy": "vertical spread", "premium_usd": 90000, "contracts": 100, "net_premium_usd": 30000, "debit_credit": "credit"}
    c = upstream_strategy_card(r)
    assert (c["type"], c["ticker"], c["net_prem"], c["legs"], c["bias"]) == ("VERTICAL_SPREAD", "SPX", -30000, [], None)
    assert upstream_strategy_card({**r, "strategy": "???"})["type"] == OTHER
    assert upstream_strategy_card({"kind": "order", "leg_count": 0}) is None


# ---------------- 服务 / 接口 / 推送 ----------------
def _row(i, now, *, size=200, price=5.0, fills=1, sweep=False, ms=0, tick="SPY"):
    return {"aggregate_id": f"a{i}", "kind": "order", "leg_count": 0, "ticker": tick, "expiration": "2026-12-18",
            "contract_symbol": f"O:{tick}261218C00{700 + i}000", "right": "C", "min_strike_usd": 700 + i,
            "occurred_at": (now + timedelta(milliseconds=ms)).isoformat(), "avg_fill_usd": price, "contracts": size, "print_count": fills,
            "nbbo_bid_usd": price - 0.1, "nbbo_ask_usd": price, "underlying_price_usd": 700.0, "min_iv_pct": 0.18, "max_iv_pct": 0.18,
            "open_interest": 50, "session_volume": size, "has_sweep": sweep}


async def test_service_replay_live_push_and_cache(settings):
    now = datetime.now(ET)
    today = now.date().isoformat()
    con = sqlite3.connect(settings.sqlite_path)
    con.execute("CREATE TABLE IF NOT EXISTS flow_live (aggregate_id TEXT PRIMARY KEY, session_date TEXT NOT NULL, "
                "ticker TEXT NOT NULL, occurred_at TEXT NOT NULL, payload TEXT NOT NULL)")

    def put(rows, day):
        con.executemany("INSERT OR REPLACE INTO flow_live(aggregate_id,session_date,ticker,occurred_at,payload) VALUES(?,?,?,?,?)",
                        [(r["aggregate_id"], day, r["ticker"], r["occurred_at"], json.dumps(r)) for r in rows])
        con.commit()
    put([_row(1, now), _row(2, now, sweep=True, fills=4, ms=5), _row(3, now, fills=3, ms=9), _row(4, now, size=1)], today)
    app = create_app(settings, start_sources=False, analytics_loop=False, scanner_loop=False)
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="on"))
    task = asyncio.create_task(srv.serve())
    while not srv.started:
        await asyncio.sleep(0.02)
    port = srv.servers[0].sockets[0].getsockname()[1]
    assert port not in (8765, 8766)
    svc = app.state.uoa
    try:
        async with await asyncio.to_thread(httpx.AsyncClient, base_url=f"http://127.0.0.1:{port}", timeout=60) as c:
            assert (await c.get("/api/scanner/uoa")).json()["status"] == "warming"
            app.state.replay.live_day = today
            svc.start()
            for _ in range(200):
                d = (await c.get("/api/scanner/uoa", params={"ticker": "SPY"})).json()
                if len(d["cards"]) == 3:
                    break
                await asyncio.sleep(0.05)
            assert [x["type"] for x in d["cards"]] == ["MULTI_FILL", "ISO_SWEEP", "BLOCK"]
            b = d["cards"][2]
            assert b["open_close"]["guaranteed_open"] == 150 and b["open_close"]["label"] == "GUARANTEED_BTO"
            assert b["bias"] == "BULLISH" and b["vol_oi"] == pytest.approx(4) and all(x["exch_cnt"] is None for x in d["cards"])
            assert d["caps"]["condition"] is False and d["replay"] is None
            assert len((await c.get("/api/scanner/uoa", params={"types": "BLOCK"})).json()["cards"]) == 1
            assert (await c.get("/api/scanner/uoa", params={"ticker": "NOPE"})).status_code == 404
            async with connect(f"ws://127.0.0.1:{port}/ws") as ws:
                await ws.send(json.dumps({"op": "subscribe", "topics": ["uoa:*"]}))
                assert json.loads(await ws.recv())["type"] == "subscribed"
                put([_row(5, datetime.now(ET)), _row(6, datetime.now(ET), tick="QQQ", ms=1)], today)
                got = {}
                while len(got) < 2:
                    for it in json.loads(await asyncio.wait_for(ws.recv(), 10))["items"]:
                        assert it["type"] == "uoa" and it["day"] == today
                        got[it["ticker"]] = [x["type"] for x in it["cards"]]
                assert got == {"SPY": ["BLOCK"], "QQQ": ["BLOCK"]}
            h = (await c.get("/api/health")).json()
            assert h["uoa"]["pushed_cards"] >= 2 and h["uoa"]["errors"] == 0 and "time_sales" in h and h["nightwatch_units"]["used"] == 0
            # 回放日：结果落缓存，重新装载直接读缓存
            await asyncio.to_thread(svc.stop)
            put([_row(11, datetime(2026, 12, 10, 11, 0, tzinfo=ET))], "2026-12-10")
            svc._stop.clear()
            svc.now_fn = lambda: datetime(2026, 12, 12, 11, 0, tzinfo=ET)
            await asyncio.to_thread(svc._load, "2026-12-10", True)
            assert (settings.data_root / "cache" / "uoa" / "2026-12-10" / "SPY.json").is_file()
            first = svc.view("SPY")["cards"]
            svc._rows = lambda *a: (_ for _ in ()).throw(AssertionError("应读缓存")) if a[1] == "SPY" else iter(())
            await asyncio.to_thread(svc._load, "2026-12-10", True)
            assert svc.view("SPY")["cards"] == first and len(first) == 1 and svc.view("SPY")["replay"] == {"day": "2026-12-10"}
    finally:
        con.close()
        srv.should_exit = True
        await task


def test_iv_pop_units_and_strict_boundary():
    from app.engine.uoa import trade_from_row, infer_open_close_probability
    from app.engine.orderflow import print_from_nightwatch
    row = _row(0, datetime(2026, 12, 10, 11, tzinfo=ET))
    def pop(**kw):
        return trade_from_row(print_from_nightwatch(row), 1, {**row, **kw}).iv_pop_bps
    def score(v, side=1):
        return infer_open_close_probability(10, 100, 30, .5, 3, 85, side, v)['p_open']
    assert pop() is None
    assert pop(iv_pop_fraction=.002) == pop(iv_pop_points=.2) == pop(iv_pop_bps=20) == 20
    assert score(20) == score(None) == score(-21)
    assert score(pop(iv_pop_fraction=.002001)) == pytest.approx(score(20) + .10)
    assert score(-21, -1) == pytest.approx(score(20) + .10)
