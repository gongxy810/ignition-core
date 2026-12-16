"""STRIKE LADDER / FEED / OTM 表 + 休市回放端点（/api/strike-ladder、/api/feed、/api/scanner/ambush）。
临时目录副本 + 随机端口，0 units，不碰 data/。"""
from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import date, datetime, timedelta, timezone

import httpx
import numpy as np
import uvicorn

from app.engine.exposures import Chain
from app.engine.orderflow import Print
from app.engine.tape import feed, ladder
from app.main import create_app
from app.services.tape_service import otm_table
from app.timeutil import ET

T0 = datetime(2026, 12, 10, 15, 0, tzinfo=timezone.utc)


def _p(i, strike, call, price, size, bid=1.0, ask=1.2, minutes=0):
    return Print(uid=f"u{i}", ticker="SPY", contract=f"SPY{strike}{'C' if call else 'P'}", expiry=date(2026, 12, 18),
                 is_call=call, strike=strike, price=price, size=size, bid=bid, ask=ask, spot=700.0, iv=0.18,
                 ts=T0 + timedelta(minutes=minutes))


def test_ladder_buckets_and_window():
    ps = [_p(1, 700, True, 1.2, 500), _p(2, 700, False, 1.0, 10), _p(3, 705, True, 2.0, 1, minutes=-30),
          _p(4, 695, False, 3.0, 300)]
    lad = ladder(ps, 701.0, rows=1)
    assert [r["strike"] for r in lad["rows"]] == [705, 700]                 # 现价上下各 1 档，降序
    r700 = lad["rows"][1]
    assert r700["call_prem"] == 1.2 * 500 * 100 and r700["call_big"] == 1 and r700["put_vol"] == 10
    assert lad["atm"] == 700 and lad["totals"]["put_prem"] == 1.0 * 10 * 100 + 3.0 * 300 * 100
    recent = ladder(ps, 701.0, since=T0 - timedelta(minutes=5), rows=5)
    assert 705 not in [r["strike"] for r in recent["rows"]]                  # 30 分钟前那笔不在实时窗


def test_feed_side_and_filters():
    ps = [_p(1, 700, True, 1.2, 500), _p(2, 700, False, 1.0, 10, minutes=1), _p(3, 690, True, 1.1, 1, bid=None, ask=None, minutes=2)]
    rows = feed(ps, min_usd=0, limit=10)
    assert [r["uid"] for r in rows] == ["u3", "u2", "u1"]                    # 新 → 旧
    assert rows[2]["side"] == 1 and rows[1]["side"] == -1 and rows[0]["side"] is None
    assert rows[2]["delta"] is not None and 0 < rows[2]["delta"] < 1
    assert [r["uid"] for r in feed(ps, min_usd=50_000)] == ["u1"]


def test_otm_table():
    K = np.array([690, 695, 700, 705, 710, 690, 695, 700, 705, 710], float)
    C = np.array([True] * 5 + [False] * 5)
    iv = np.array([.30, .25, .20, .22, .26, .35, .28, .21, .19, .18])
    ch = Chain(strike=K, is_call=C, expiry=[date(2026, 12, 18)] * 10, iv=iv, oi=np.ones(10), volume=np.ones(10),
               bid=np.ones(10), ask=np.ones(10) * 1.1, delta_vendor=np.full(10, .5), meta={})
    t = otm_table(ch, 701.0, ("2026-12-18", 0.20), datetime(2026, 12, 10, 12, tzinfo=ET), n=3)
    assert t["status"] == "ok" and t["atm_iv"] == 0.20
    assert [(r["right"], r["strike"]) for r in t["rows"]] == [("P", 690), ("P", 695), ("C", 710)]
    assert all((r["right"] == "C") == (r["strike"] > 701) for r in t["rows"])


# ---------------- 端点：休市回放 12/10（临时库副本里写几行 flow_live）----------------
FLOW = [{"aggregate_id": f"t{i}", "kind": "order", "occurred_at": f"2026-12-10T20:5{i}:05Z", "ticker": "SPY",
         "contract_symbol": "O:SPY261218C00700000", "expiration": "2026-12-18", "right": "C" if i % 2 else "P",
         "strike": 700.0 + i, "contracts": 100 * (i + 1), "avg_fill_usd": 1.2, "nbbo_bid_usd": 1.0, "nbbo_ask_usd": 1.2,
         "underlying_price_usd": 700.0, "min_iv_pct": 0.18, "max_iv_pct": 0.18} for i in range(4)]


async def test_endpoints_replay(settings):
    con = sqlite3.connect(settings.sqlite_path)
    con.execute("CREATE TABLE IF NOT EXISTS flow_live (aggregate_id TEXT PRIMARY KEY, session_date TEXT NOT NULL, "
                "ticker TEXT NOT NULL, occurred_at TEXT NOT NULL, payload TEXT NOT NULL)")
    con.executemany("INSERT INTO flow_live VALUES(?,?,?,?,?)",
                    [(r["aggregate_id"], "2026-12-10", "SPY", r["occurred_at"], json.dumps(r)) for r in FLOW])
    con.commit()
    con.close()
    sat = datetime(2026, 12, 12, 11, 0, tzinfo=ET)
    settings = settings.model_copy(update={"SCANNER_TICKERS": "SPY,QQQ,SPX"})
    app = create_app(settings, start_sources=False, analytics_loop=False, scanner_loop=False,
                     replay_kwargs={"now_fn": lambda: sat})
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="on"))
    task = asyncio.create_task(srv.serve())
    while not srv.started:
        await asyncio.sleep(0.02)
    port = srv.servers[0].sockets[0].getsockname()[1]
    assert port not in (8765, 8766)
    for _ in range(500):
        if app.state.replay.day:
            break
        await asyncio.sleep(0.02)
    app.state.tape.now_fn = lambda: sat
    try:
        async with await asyncio.to_thread(httpx.AsyncClient, base_url=f"http://127.0.0.1:{port}", timeout=60) as c:
            lad = (await c.get("/api/strike-ladder", params={"symbol": "SPY", "mode": "day"})).json()
            assert lad["status"] == "ok" and lad["day"] == "2026-12-10" and lad["replay"]["day"] == "2026-12-10"
            assert {r["strike"] for r in lad["rows"]} == {700.0, 701.0, 702.0, 703.0}
            fd = (await c.get("/api/feed", params={"symbol": "SPY", "limit": 2})).json()
            assert fd["status"] == "ok" and [r["uid"] for r in fd["rows"]] == ["t3", "t2"]
            oi = (await c.get("/api/strike-ladder", params={"symbol": "SPX", "mode": "oi"})).json()
            assert oi["status"] in ("pending", "ok")                        # SPX 链走 OpenD，不再 unavailable
            sc = (await c.get("/api/scanner/ambush")).json()           # 秒回：骨架 / 部分结果，不等扫描
            assert len(sc["cards"]) == len(settings.scanner_tickers())
            for _ in range(300):
                if sc["status"] == "ok" and not sc.get("partial"):
                    break
                await asyncio.sleep(0.05)
                sc = (await c.get("/api/scanner/ambush")).json()
            assert sc["status"] == "ok" and len(sc["cards"]) == len(settings.scanner_tickers())
            assert (await c.get("/api/strike-ladder", params={"symbol": "SPY", "mode": "x"})).status_code == 400
            qs = {q["ticker"]: q for q in (await c.get("/api/quotes")).json()["quotes"]}
            assert set(qs) == set(settings.TICKERS) and qs["SPY"]["last"] is not None
    finally:
        srv.should_exit = True
        await asyncio.wait_for(task, 30)
