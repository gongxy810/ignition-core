"""阶段 2 端到端：uvicorn 随机端口 + 注入链快照 + 本机回环夜航社推送。0 units，不碰正式 data/。"""
from __future__ import annotations

import asyncio
import json

import httpx
import numpy as np
import pytest
import uvicorn
import websockets
from websockets.asyncio.client import connect

from app.main import create_app
from tests.conftest import FAKE_SDK, FakeCtx
from tests.test_feed import FakeUpstream, _Tok


def fake_chain_rows(spot=700.0, exp="2026-12-18"):
    rows = []
    for k in np.arange(660, 741, 5.0):
        for typ in ("CALL", "PUT"):
            oi = max(0, (k - 690) if typ == "CALL" else (710 - k)) * 100 + 50
            rows.append({"option_type": typ, "option_strike_price": k, "strike_time": exp,
                         "option_implied_volatility": 18.0, "option_open_interest": oi, "volume": oi / 3,
                         "bid_price": 1.0, "ask_price": 1.2, "option_delta": 0.5 if typ == "CALL" else -0.5,
                         "update_time": "2026-12-10 15:00:00"})
    return spot, rows


FLOW_ROW = {"aggregate_id": "e2e-1", "kind": "order", "occurred_at": "2026-12-10T20:00:05Z", "ticker": "SPY",
            "contract_symbol": "O:SPY261218C00700000", "expiration": "2026-12-18", "right": "C", "strike": 700.0,
            "contracts": 10, "avg_fill_usd": 1.2, "nbbo_bid_usd": 1.0, "nbbo_ask_usd": 1.2,
            "underlying_price_usd": 700.0, "min_iv_pct": 0.18, "max_iv_pct": 0.18, "contains_stock_leg": False}


class E2EUpstream(FakeUpstream):
    ready: asyncio.Event | None = None  # 测试在链快照加载后才放行 flow 行（验证链 delta 优先）

    async def handler(self, ws):
        self.connections += 1
        await ws.send(json.dumps({"type": "hello"}))
        sub = json.loads(await ws.recv())
        self.subs.append(sub)
        await ws.send(json.dumps({"type": "subscribed", "id": sub.get("id")}))
        if sub["channel"] == "flow":
            await self.ready.wait()
            await ws.send(json.dumps({"type": "flow", "rows": [FLOW_ROW]}))
        else:
            for i, px in enumerate((7001.0, 7003.5, 6999.0)):
                await ws.send(json.dumps({"type": "data", "channel": "index-price",
                                          "rows": [{"ticker": "SPX", "index_points": px,
                                                    "as_of": f"2026-12-10T20:00:0{i}Z"}]}))
            await ws.send(json.dumps({"type": "data", "channel": "index-price",
                                      "rows": [{"ticker": "SPX", "index_points": 7002.0, "as_of": "2026-12-10T20:01:01Z"}]}))
        await ws.wait_closed()


@pytest.fixture
async def stage2(settings):
    up = E2EUpstream({})
    up.ready = asyncio.Event()
    wsrv = await websockets.serve(up.handler, "127.0.0.1", 0, subprotocols=["dataplus-v1"])
    wurl = f"ws://127.0.0.1:{wsrv.sockets[0].getsockname()[1]}"
    opend = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
    s = settings.model_copy(update={"SPX_YAHOO_ENABLED": False, "MOOMOO_ENABLED": True, "OPEND_PORT": opend.sockets[0].getsockname()[1],
                                    "NIGHTWATCH_ENABLED": True, "DEALER_GEX_API_KEY": "k",
                                    "ORDERFLOW_PUBLISH_S": 0.1, "CHAIN_INTERVAL_S": 3600})
    ctx = FakeCtx()
    app = create_app(s, nightwatch_kwargs={"transport": httpx.MockTransport(lambda req: httpx.Response(200, json={}))},
                     moomoo_kwargs={"sdk": FAKE_SDK, "ctx_factory": lambda h, p: ctx},
                     chain_kwargs={"fetch": lambda t: fake_chain_rows()},
                     stream_kwargs={"token": _Tok(wurl), "gate": lambda: True,
                                    "connect": lambda u, tok: connect(u, subprotocols=["dataplus-v1", tok])})
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    task = asyncio.create_task(srv.serve())
    while not srv.started:
        await asyncio.sleep(0.02)
    yield f"127.0.0.1:{srv.servers[0].sockets[0].getsockname()[1]}", app, up
    srv.should_exit = True
    await asyncio.wait_for(task, 15)
    wsrv.close()
    opend.close()
    await wsrv.wait_closed()
    await opend.wait_closed()


async def _until(pred, t=8.0):
    for _ in range(int(t / 0.05)):
        if await pred() if asyncio.iscoroutinefunction(pred) else pred():
            return True
        await asyncio.sleep(0.05)
    return False


async def test_stage2_end_to_end(stage2):
    addr, app, up = stage2
    c = await asyncio.to_thread(httpx.AsyncClient, base_url=f"http://{addr}")
    assert await _until(lambda: app.state.chain.levels("SPY").get("status") == "ok")
    up.ready.set()
    async with websockets.connect(f"ws://{addr}/ws") as ws:
        await ws.send(json.dumps({"op": "subscribe", "topics": ["flow:SPY", "levels:SPY", "quote:SPX"]}))
        seen = set()
        for _ in range(40):
            msg = json.loads(await asyncio.wait_for(ws.recv(), 5))
            for it in msg.get("items", []):
                seen.add(it["type"])
            if {"flow", "levels", "quote"} <= seen:
                break
        assert {"flow", "levels", "quote"} <= seen, seen

    async with c:
        f = (await c.get("/api/flow", params={"ticker": "SPY"})).json()
        assert f["status"] == "ok"
        assert f["hiro"]["call_shares"] == pytest.approx(10 * 100 * 0.5)  # 链 delta 优先（0.5），非 BSM
        assert f["counts"]["delta_chain"] == 1 and f["tide"]["ncp"] == pytest.approx(1.2 * 10 * 100)
        assert (await c.get("/api/flow", params={"ticker": "QQQ"})).json()["status"] in ("waiting", "unavailable")

        lv = (await c.get("/api/levels", params={"ticker": "SPY"})).json()
        assert lv["status"] == "ok" and lv["source"] == "moomoo"
        lab = lv["labels"]
        assert lab["CW"]["value"] is not None and lab["PW"]["value"] is not None
        # U1–U3：MAG = Abs Gamma；SUP/RES = GEX Levels 现价下/上最近（无则 PW/CW）
        assert lab["MAG"]["value"] == lv["abs_gamma"]
        gl = [x["strike"] for x in lv["gex_levels"]["levels"]]
        below, above = [k for k in gl if k < lv["spot"]], [k for k in gl if k > lv["spot"]]
        assert lab["SUP"]["value"] == (max(below) if below else lv["put_wall"])
        assert lab["RES"]["value"] == (min(above) if above else lv["call_wall"])
        assert "by_strike" not in lv
        spx = (await c.get("/api/levels", params={"ticker": "SPX"})).json()
        assert spx["status"] == "no_source" and spx["labels"]["CW"]["value"] is None
        exps = (await c.get("/api/exposures", params={"ticker": "SPY"})).json()
        assert len(exps["by_strike"]["strike"]) > 10

        fh = (await c.get("/api/feed-health")).json()
        assert fh["streams"]["flow"]["fsm"] == "STREAMING" and fh["streams"]["index"]["ticks_in"] >= 4
        assert fh["streams"]["flow"]["lease"]["held"]
        tk = {t["ticker"]: t for t in (await c.get("/api/tickers")).json()["tickers"]}
        assert tk["SPX"]["live"] and tk["SPX"]["capabilities"]["index_cash_spx"]["source"] == "nightwatch_index"
        assert tk["SPY"]["capabilities"]["option_flow"]["source"] == "nightwatch_flow"
        assert tk["SPY"]["capabilities"]["dealer_gex"]["status"] == "unavailable"  # REST 未调度

        # SPX 1m：20:00 分钟（美东 15:00）在下一分钟首个 tick 到来时落库；无成交量
        ok = await _until(lambda: any(b["time_str"] == "15:01" for b in app.state.klines.bars("SPX", "2026-12-10")))
        assert ok
        bar = next(b for b in await app.state.klines.abars("SPX", "2026-12-10") if b["time_str"] == "15:01")
        # 进程启动后的第一根与库里同分钟旧 K 线合并（临时副本里本就有 15:01 这根）：收盘取新值、低点含新低、无成交量
        assert bar["close"] == 6999.0 and bar["low"] <= 6999.0 and bar["high"] >= 7003.5 and bar["volume"] is None

        # Flow Pulse 回放：指定日从本地库重算；未来日 / 非法日期不报 500
        pulse = {}
        async def replayed():
            pulse.update((await c.get("/api/pulse", params={"ticker": "SPY", "day": "2026-12-10"})).json())
            return pulse["status"] != "building"
        assert await _until(replayed, 30)
        assert pulse["status"] == "ok" and pulse["day"] == "2026-12-10" and {"markers", "otm_wing", "bid_telemetry"} <= set(pulse)
        assert (await c.get("/api/pulse", params={"ticker": "SPY", "day": "2099-01-05"})).json()["status"] == "no_session"
        assert (await c.get("/api/pulse", params={"ticker": "SPY", "day": "2026-13-40"})).status_code == 400

        lag = (await c.get("/api/health")).json()["loop_lag_ms"]
        assert lag["max"] < 250, lag
    assert {s["channel"] for s in up.subs} == {"flow", "index-price"}
