"""端到端：真实 uvicorn（随机端口）+ 假 OpenD（本机回环随机端口，只做 TCP 探测）+ 假 SDK 推送。0 units。"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import time

import httpx
import pytest
import uvicorn
import websockets

from app.main import create_app
from tests.conftest import FAKE_SDK, SAMPLE_DAY, FakeCtx


@pytest.fixture
async def fake_opend():
    srv = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
    yield srv.sockets[0].getsockname()[1]
    srv.close()
    await srv.wait_closed()


@pytest.fixture
async def server(settings, fake_opend):
    ctx = FakeCtx()
    s = settings.model_copy(update={"MOOMOO_ENABLED": True, "OPEND_PORT": fake_opend})
    app = create_app(s, moomoo_kwargs={"sdk": FAKE_SDK, "ctx_factory": lambda h, p: ctx, "health_interval_s": 0.2})
    cfg = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="on")
    srv = uvicorn.Server(cfg)
    task = asyncio.create_task(srv.serve())
    for _ in range(200):
        if srv.started:
            break
        await asyncio.sleep(0.02)
    port = srv.servers[0].sockets[0].getsockname()[1]
    assert port not in (8765, 8766)
    yield f"127.0.0.1:{port}", ctx, app
    srv.should_exit = True
    await asyncio.wait_for(task, 15)


async def _client(addr):
    """httpx 客户端在线程池里构造（同步加载 SSL 证书），测试本身也不卡事件循环。"""
    return await asyncio.to_thread(httpx.AsyncClient, base_url=f"http://{addr}")


async def _wait(pred, timeout=5.0):
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if pred():
            return True
        await asyncio.sleep(0.02)
    return False


async def test_paper_routes_use_separate_database(server):
    addr, _, app = server
    async with await _client(addr) as client:
        initial = await client.get("/api/paper/state")
        assert initial.status_code == 200
        assert initial.json()["enabled"] is False
        config = {**initial.json()["config"], "target_delta": 0.45}
        assert (await client.put("/api/paper/config", json=config)).json()["config"] == config
        assert (await client.put("/api/paper/enabled", json={"enabled": True})).json()["enabled"]
        assert (await client.get("/api/paper/positions")).json() == []
        assert (await client.get("/api/paper/history")).json() == []
        assert (await client.get("/api/paper/stats")).json()["trades"] == 0
        assert (await client.post("/api/paper/close", json={"trade_id": 1})).status_code == 409
    assert (app.state.settings.data_root / "paper_trades.db").is_file()
    with sqlite3.connect(app.state.settings.sqlite_path.as_uri() + "?mode=ro", uri=True) as main:
        assert main.execute("SELECT 1 FROM sqlite_master WHERE name='signal_receipts'").fetchone() is None


async def test_end_to_end(server, monkeypatch):
    from datetime import datetime
    from types import SimpleNamespace
    from app.sources import moomoo_source
    monkeypatch.setattr(moomoo_source,"time",SimpleNamespace(time=lambda:datetime.fromisoformat("2026-12-11T09:31:06-05:00").timestamp()))
    addr, ctx, app = server
    assert await _wait(lambda: app.state.moomoo.state.status == "connected")
    codes, types_, push = ctx.subscribed
    assert sorted(codes) == ["US.NVDA", "US.QQQ", "US.SPY"] and push is True  # 无 US..SPX，推送模式

    async with await _client(addr) as c:
        h = (await c.get("/api/health")).json()
        assert h["sources"]["moomoo"]["status"] == "connected"
        assert h["sources"]["nightwatch"]["status"] == "disabled"
        tk = {t["ticker"]: t for t in (await c.get("/api/tickers")).json()["tickers"]}
        assert tk["SPY"]["live"] and tk["NVDA"]["live"]
        assert not tk["SPX"]["live"] and tk["SPX"]["capabilities"]["option_chain"]["status"] == "unavailable"
        assert tk["SPX"]["capabilities"]["moc_imbalance"]["status"] == "no_source"
        k = (await c.get("/api/klines", params={"ticker": "SPY", "day": SAMPLE_DAY})).json()
        assert k["status"] == "ok" and len(k["bars"]) > 300 and k["bars"][-1]["volume"] is not None
        assert (await c.get("/api/klines", params={"ticker": "NVDA"})).json()["status"] == "unavailable"
        assert (await c.get("/api/klines", params={"ticker": "ZZZ"})).status_code == 404
        moc = (await c.get("/api/moc")).json()
        assert moc["status"] == "no_source" and moc["imbalance_usd"] is None

    async with websockets.connect(f"ws://{addr}/ws") as ws:
        await ws.send(json.dumps({"op": "subscribe", "topics": ["bar:SPY", "trade:SPY", "quote:*"]}))
        assert json.loads(await ws.recv())["type"] == "subscribed"
        ctx.push("kline", [{"code": "US.SPY", "time_key": "2026-12-11 09:31:00", "open": 700.0, "high": 701.0,
                            "low": 699.5, "close": 700.5, "volume": 12345, "turnover": 8.6e6, "k_type": "K_1M"}])
        ctx.push("ticker", [{"code": "US.SPY", "time": "2026-12-11 09:31:05", "price": 700.4, "volume": 100,
                             "ticker_direction": "BUY", "sequence": 1}])
        ctx.push("quote", [{"code": "US.SPY", "last_price": 700.4, "volume": 99999}])
        got = []
        while len(got) < 3:
            got += json.loads(await asyncio.wait_for(ws.recv(), 3))["items"]
        types_ = {m["type"] for m in got}
        assert types_ == {"bar", "trade", "quote"}
        bar = next(m for m in got if m["type"] == "bar")["bar"]
        assert bar["volume"] == 12345 and bar["time_str"] == "09:31"

    ks = app.state.klines
    for _ in range(100):  # 读放线程池，测试本身也不阻塞事件循环
        if any(b["volume"] == 12345 for b in await ks.abars("SPY", "2026-12-11")):
            break
        await asyncio.sleep(0.05)
    else:
        pytest.fail("推送的 K 线没有落库")

    async with await _client(addr) as c:
        lag = (await c.get("/api/health")).json()["loop_lag_ms"]
    assert lag["max"] < 250, lag


async def test_opend_unreachable_never_builds_ctx(settings):
    def boom(h, p):
        raise AssertionError("OpenD 不可达时不应构造上下文")

    s = settings.model_copy(update={"MOOMOO_ENABLED": True, "OPEND_PORT": 1, "OPEND_PROBE_TIMEOUT_S": 0.2})
    app = create_app(s, moomoo_kwargs={"sdk": FAKE_SDK, "ctx_factory": boom})
    async with app.router.lifespan_context(app):
        assert await _wait(lambda: app.state.moomoo.state.status == "unreachable", 3)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            tk = {t["ticker"]: t for t in (await c.get("/api/tickers")).json()["tickers"]}
        assert not any(t["live"] for t in tk.values())  # 全部置灰，接口正常
        assert tk["SPY"]["capabilities"]["kline_1m"]["source"] == "local"


async def test_moomoo_reconnects_after_health_failure(server):
    addr, ctx, app = server
    assert await _wait(lambda: app.state.moomoo.state.status == "connected")
    ctx.healthy = False
    assert await _wait(lambda: app.state.moomoo.counters["reconnects"] >= 1, 5)
    ctx.healthy = True
    assert await _wait(lambda: app.state.moomoo.state.status == "connected", 5)
