"""规格 2.3：HIRO 豁免、Tide 封顶 / 中点剔除 / OTM Only、符号、滚动窗、篮子、量程回退与接口推送。
临时目录副本 + 随机端口，0 units，不碰 data/。"""
from __future__ import annotations

import asyncio
import json
import random
import sqlite3
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest
import uvicorn
from websockets.asyncio.client import connect

from app.engine import flow_panel as fp
from app.engine.orderflow import OrderflowEngine, Print, classify_option_tick
from app.main import create_app
from app.timeutil import ET

BASE = dict(is_call=True, dte=3, price=2.0, size=10, mult=100, delta=0.4, spot=700.0, cond="I", d_strict=1, d_full=1)


def C(**kw) -> dict:
    return dict(zip(fp.FIELDS, fp.contribution(**{**BASE, **kw})))


# ---------------- 隔离清洗 ----------------
def test_hiro_exempt_codes():
    assert fp.HIRO_EXEMPT == set("ABCDEFGH") | {"c", "d", "h", "k", "n", "o", "p", "q", "r", "s", "u", "v"}
    for code in fp.HIRO_EXEMPT:
        r = C(cond=code)
        assert r["call_sh"] == r["call_usd"] == 0
        assert r["ncp"] == (0 if code in "uvABCDEFGH" else 2000)      # Tide 只剔除 u、v
    for code in ("I", "S", "a", "f", None):
        assert C(cond=code)["call_sh"] == 400
    for code in "ABCDEFGH":
        assert not any(C(cond=code).values())
    assert C(d_full=0)["call_sh"] == 0 and C(d_full=0)["ncp"] == 2000


def test_tide_cap_mid_and_otm():
    big = C(price=50, size=1000, d_strict=-1)                 # 500 万 → 封顶 200 万，Δ 加权不封顶
    assert big["ncp"] == -2_000_000 and big["dw"] == pytest.approx(-5_000_000 * 0.4)
    assert C(price=200, size=100)["ncp"] == 2_000_000 == C(price=200, size=100)["ncp_otm"]
    mid = C(d_strict=0, d_full=-1)
    assert mid["ncp"] == mid["dw"] == 0 and mid["call_sh"] == -400
    for dl, otm in ((0.49, True), (0.50, False), (0.9, False)):
        assert (C(delta=dl)["ncp_otm"] != 0) is otm and C(delta=dl)["ncp"] == 2000
    assert C(is_call=False, delta=-0.49)["npp_otm"] == 2000 and C(is_call=False, delta=-0.5)["npp_otm"] == 0


@pytest.mark.parametrize("call,d,sh_sign,dw_sign", [(True, 1, 1, 1), (True, -1, -1, -1), (False, 1, -1, -1), (False, -1, 1, 1)])
def test_signs_four_quadrants(call, d, sh_sign, dw_sign):
    r = C(is_call=call, delta=0.4 if call else -0.4, d_strict=d, d_full=d, dte=0)
    side = "call" if call else "put"
    assert r[f"{side}_sh"] == pytest.approx(sh_sign * 400) and r[f"{side}_usd"] == pytest.approx(sh_sign * 280_000)
    assert r["dte0_usd"] == r[f"{side}_usd"] and r["dte0_sh"] == r[f"{side}_sh"]
    assert r["ncp" if call else "npp"] == d * 2000 and r["dw"] == pytest.approx(dw_sign * 800)
    assert C(dte=1)["dte0_usd"] == 0


def test_guards():
    for bad in (dict(size=None), dict(size=0), dict(size=float("nan")), dict(mult=0)):
        assert not any(C(**bad).values())
    r = C(delta=None)
    assert r["call_sh"] == r["dw"] == r["ncp_otm"] == 0 and r["ncp"] == 2000    # 缺 Δ：净权利金仍可算
    r = C(spot=None)
    assert r["call_sh"] == 400 and r["call_usd"] == 0
    assert C(price=float("inf"))["ncp"] == 0


# ---------------- 与现有引擎同口径 ----------------
def test_matches_existing_engine():
    rnd = random.Random(3)
    t0 = datetime(2026, 12, 10, 15, 0, tzinfo=timezone.utc)
    eng = OrderflowEngine(delta_lookup=lambda t, e, c, k: (0.5 if c else -0.5) * (700 / k) ** (20 if c else -20))
    a, b = fp.FlowBook(), fp.FlowBook()
    last: dict = {}
    for i in range(2000):
        k, call = rnd.choice([690, 700, 710]), rnd.random() < 0.5
        px = round(rnd.choice([1.0, 1.05, 1.1, 1.15, 1.2]), 2)
        p = Print(uid=f"u{i}", ticker="SPY", contract=f"{k}{call}", expiry=date(2026, 12, 10 + rnd.choice([0, 1])), is_call=call, strike=k,
                  price=px, size=rnd.choice([1, 5, 30_000]), bid=1.0, ask=1.2, spot=700.0, iv=0.2, ts=t0 + timedelta(seconds=7 * i % 9000))
        eng.ingest(p)
        prev = last.get(p.contract)
        ld = None if prev is None else prev[0] if abs(prev[0] - px) > 1e-9 else prev[1]
        s, f, _ = classify_option_tick(px, 1.0, 1.2, 0, 0, ld)
        if prev is None or abs(prev[0] - px) > 1e-9:
            last[p.contract] = (px, prev[0] if prev else None)
        a.apply_engine(None, eng.flows["SPY"].contrib[p.uid])
        b.update(p.ts, is_call=call, dte=(p.expiry - date(2026, 12, 10)).days, price=px, size=p.size, mult=100,
                 delta=eng.delta_lookup("SPY", None, call, k), spot=700.0, cond=None, d_strict=s, d_full=f)
    ca, cb = a.columns(), b.columns()
    assert ca["time"] == cb["time"]
    for k in fp.FIELDS:
        assert ca[k] == pytest.approx(cb[k], abs=1.0), k
    snap = eng.snapshot("SPY")
    v = fp.panel_series(ca)
    assert v["total_usd"][-1] == pytest.approx(snap["hiro"]["total_usd"], abs=1) and v["net"][-1] == pytest.approx(snap["tide"]["net"], abs=1)
    assert v["dw"][-1] == pytest.approx(snap["tide"]["delta_weighted_prem"], abs=1)
    for w in fp.WINDOWS_MIN:
        assert fp.rolling(ca["time"], v["total_usd"], w)[-1] == pytest.approx(snap["hiro"]["windows_usd"][f"{w}m"], abs=1)


def test_revision_replaces_contribution():
    eng, bk = OrderflowEngine(delta_lookup=lambda *_: 0.5), fp.FlowBook()
    t = datetime(2026, 12, 10, 15, 0, tzinfo=timezone.utc)
    mk = lambda sz: Print(uid="x", ticker="SPY", contract="c", expiry=date(2026, 12, 18), is_call=True, strike=700, price=1.2, size=sz,  # noqa: E731
                          bid=1.0, ask=1.2, spot=700.0, iv=0.2, ts=t)
    for sz in (10, 4):
        old = eng.flows["SPY"].contrib.get("x") if "SPY" in eng.flows else None
        eng.ingest(mk(sz))
        bk.apply_engine(old, eng.flows["SPY"].contrib.get("x"))
    assert bk.columns()["call_sh"] == [200.0] and bk.columns()["ncp"] == [480.0]


# ---------------- 滚动窗 / 篮子 / 量程 ----------------
def cols(times, usd, sh=None, **kw):
    z = [0.0] * len(times)
    return {"time": times, **{k: list(z) for k in fp.FIELDS}, "call_usd": usd, "call_sh": sh or list(usd), **kw}


def test_rolling_windows():
    t = [60 * i for i in range(1, 71)]
    cum = [float(i) for i in range(1, 71)]
    for w in (5, 15, 60):
        r = fp.rolling(t, cum, w)
        assert r[-1] == w and r[0] == 1 and r[w - 1] == w
    assert fp.rolling([60, 600], [5.0, 9.0], 5) == [5.0, 4.0]       # 中间无成交的分钟：取 t−W 之前最近累计值
    assert fp.rolling([60], None, 5) is None
    p = fp.panel_series(cols(t, cum, ncp=cum, ncp_otm=[2 * x for x in cum]), window=5, otm_only=True)
    assert p["total_usd"][-1] == 5 and p["ncp"][-1] == 10 and p["net"][-1] == 10


def test_basket_sum_usd_only():
    assert fp.BASKETS["SP500"] == ("SPX", "SPY", "XSP")
    c = fp.combine([cols([60, 180], [1.0, 3.0]), cols([120, 180], [10.0, 20.0]), cols([60], [100.0])])
    assert c["time"] == [60, 120, 180] and c["call_usd"] == [101.0, 111.0, 123.0]
    assert c["call_sh"] is None and fp.panel_series(c)["total_sh"] is None
    assert fp.combine([cols([60], [1.0])])["call_sh"] == [1.0]
    assert fp.combine([]) is None and fp.combine([None]) is None


def test_gauge_fallback_and_percentile():
    d = [(f"d{i}", [-10.0 - i, 10.0 + i]) for i in range(40)]
    g = fp.gauge(0.0, d[:4])
    assert g["status"] == "insufficient_sample" and g["pct_30d"] is None and g["range_30d"] == [-13, 13] and g["beyond"] is None
    g = fp.gauge(7.0, d[:5])
    assert g["status"] == "partial" and g["days"] == 5 and g["pct_5d"] == 75.0
    g = fp.gauge(1000.0, d)
    assert g["status"] == "ok" and g["days"] == 30 and g["pct_30d"] == 100.0 and g["beyond"]
    assert fp.gauge(None, d)["pct_30d"] is None and fp.gauge(1.0, [])["range_30d"] is None
    assert fp.gauge(0.0, [("a", None)] * 9)["days"] == 0


def test_day_range_and_completeness():
    c = cols([fp.OPEN_MIN * 60, 600 * 60, fp.CLOSE_MIN * 60, 970 * 60], [99.0, -5.0, 7.0, 500.0])
    assert fp.day_range(c)["usd"] == [-5.0, 7.0]                      # 只看 09:30–16:00
    full = {i: 100 for i in range(19, 32)}
    assert fp.is_complete_day(full) and not fp.is_complete_day({**full, 25: 9}) and not fp.is_complete_day({})


def test_from_snapshot_marks_missing_shares():
    s = {"series": [{"time": 60, "hiro_0dte_usd": 1, "ncp": 2, "npp": 3, "ncp_otm": 4, "npp_otm": 5}, {"time": 120, "ncp": 6, "npp": 7}],
         "hiro_ohlc": {"single:any": [{"time": 60, "c": 3, "call": {"c": 1}, "put": {"c": 2}}]}}
    c = fp.from_flow_snapshot(s)
    assert c["call_usd"] == [1, 1] and c["call_sh"] is None and c["dw"] is None
    v = fp.panel_series(c)
    assert v["total_usd"] == [3, 3] and v["total_sh"] is None and v["dw"] is None
    assert fp.from_flow_snapshot({}) is None


# ---------------- 服务 / 接口 / 推送 ----------------
def _row(i, ts, tick="SPY", right="C", size=10):
    return {"aggregate_id": f"{tick}{i}", "kind": "order", "leg_count": 0, "ticker": tick, "expiration": "2026-12-18",
            "contract_symbol": f"O:{tick}{right}700", "right": right, "min_strike_usd": 700, "occurred_at": ts.isoformat(),
            "avg_fill_usd": 1.2, "contracts": size, "nbbo_bid_usd": 1.0, "nbbo_ask_usd": 1.2, "underlying_price_usd": 700.0,
            "min_iv_pct": 0.18, "max_iv_pct": 0.18}


async def test_service_live_push_replay_and_history(settings):
    con = sqlite3.connect(settings.sqlite_path)
    con.execute("CREATE TABLE IF NOT EXISTS flow_live (aggregate_id TEXT PRIMARY KEY, session_date TEXT NOT NULL, "
                "ticker TEXT NOT NULL, occurred_at TEXT NOT NULL, payload TEXT NOT NULL)")
    day = datetime(2026, 12, 11, 9, 30, 5, tzinfo=ET)
    hist = [_row(f"h{m}", day + timedelta(minutes=m), size=1 + m % 7) for m in range(390)]
    con.executemany("INSERT INTO flow_live VALUES(?,?,?,?,?)", [(r["aggregate_id"], "2026-12-11", "SPY", r["occurred_at"], json.dumps(r)) for r in hist])
    con.commit()
    con.close()
    app = create_app(settings, start_sources=False, analytics_loop=False, scanner_loop=False, replay_flow=False)
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="on"))
    task = asyncio.create_task(srv.serve())
    while not srv.started:
        await asyncio.sleep(0.02)
    port = srv.servers[0].sockets[0].getsockname()[1]
    assert port not in (8765, 8766)
    svc, rp, flow = app.state.flow_panel, app.state.replay, app.state.flow
    live = datetime(2026, 12, 14, 10, 0, 1, tzinfo=ET)
    svc.now_fn = lambda: live
    try:
        async with await asyncio.to_thread(httpx.AsyncClient, base_url=f"http://127.0.0.1:{port}", timeout=60) as c:
            async def view(**kw):
                return (await c.get("/api/flow/panel", params=kw)).json()
            assert (await c.get("/api/flow/panel", params={"ticker": "NOPE"})).status_code == 404
            assert (await c.get("/api/flow/panel", params={"ticker": "SPY", "window": 7})).status_code == 400
            rp.live_day, rp.now_fn = "2026-12-14", lambda: live
            assert (await view(ticker="SPY"))["status"] == "waiting"
            assert svc.tick() == 0                                           # 无订阅：不产生推送
            async with connect(f"ws://127.0.0.1:{port}/ws") as ws:
                await ws.send(json.dumps({"op": "subscribe", "topics": ["flowpanel:SPY", "flowpanel:SP500"]}))
                assert json.loads(await ws.recv())["type"] == "subscribed"
                flow.submit_rows([_row(1, live), _row(2, live, right="P"), _row(3, live, tick="SPX")])
                got = {}
                while len(got) < 2 or got["SP500"]["call_usd"] <= got["SPY"]["call_usd"]:
                    for it in json.loads(await asyncio.wait_for(ws.recv(), 10))["items"]:
                        assert it["type"] == "flowpanel" and it["day"] == "2026-12-14"
                        got[it["ticker"]] = it["point"]
                assert got["SPY"]["call_sh"] > 0 > got["SPY"]["put_sh"] and got["SP500"]["call_sh"] is None
            v = await view(ticker="SPY")
            assert v["status"] == "ok" and v["replay"] is None and v["latest"]["ncp"] == v["latest"]["npp"] == 1200
            snap = flow.engine.snapshot("SPY")["hiro"]
            assert v["latest"]["total_sh"] == pytest.approx(snap["total_shares"], abs=0.1) and v["latest"]["total_usd"] == pytest.approx(snap["total_usd"], abs=1)
            assert v["gauge"]["usd"]["status"] == "insufficient_sample" and set(v["windows"]) == {"5m", "15m", "60m"}
            b = await view(ticker="SP500", window=5, otm_only=True)
            assert b["basket"] and b["missing"] == ["XSP"] and b["series"]["total_sh"] is None
            h = (await c.get("/api/health")).json()
            assert h["flow_panel"]["pushed"] >= 2 and h["flow_panel"]["errors"] == 0 and h["nightwatch_units"]["used"] == 0
            assert {"uoa", "time_sales", "pressure_map", "warmup"} <= set(h)
            for _ in range(200):  # 原 HIRO 接口读定时发布的快照，机器繁忙时首次发布会晚几拍
                if (st := (await c.get("/api/flow", params={"ticker": "SPY"})).json()["status"]) == "ok":
                    break
                await asyncio.sleep(0.05)
            assert st == "ok"
            # 历史补算 → 归档 → 回放视图；量程只算之前的完整日
            await asyncio.to_thread(svc.backfill)
            a = svc._read("2026-12-11", "SPY")
            assert a["complete"] and a["rows"] == 390 and (settings.data_root / "cache/flow_panel/2026-12-11/SPY.json").is_file()
            assert (await view(ticker="SPY"))["gauge"]["usd"]["days"] == 1
            rp.live_day, rp.day = None, "2026-12-11"
            v = await view(ticker="SPY")
            assert v["replay"] == {"day": "2026-12-11"} and v["series"]["total_sh"][-1] > 0 and not v["partial"]
            # 跨日：旧簿清空
            svc.on_reset("2026-12-15")
            assert svc.day == "2026-12-15" and not svc._books
    finally:
        srv.should_exit = True
        await task


def test_report_codes_reach_live_aggregator_and_undo():
    from app.engine.orderflow import print_from_nightwatch
    eng = OrderflowEngine(delta_lookup=lambda *args: .5)
    r = _row(1, datetime(2026, 12, 11, 11, tzinfo=ET))
    eng.ingest(print_from_nightwatch(r))
    assert eng.snapshot('SPY')['hiro']['total_usd'] != 0
    for code in fp.HIRO_EXEMPT:
        eng.ingest(print_from_nightwatch({**r, 'condition_code': code}))
        assert eng.snapshot('SPY')['hiro']['total_usd'] == 0
